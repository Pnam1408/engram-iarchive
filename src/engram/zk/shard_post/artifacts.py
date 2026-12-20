"""Local resolution and integrity validation for immutable circuit bundles."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
import hashlib
import json
from pathlib import Path
import re

from engram.processing.exceptions import InvalidArtifactError
from .models import CircuitArtifactId, CircuitArtifactManifest, ShardPoStCircuitConfig

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class CircuitArtifactError(InvalidArtifactError):
    """Base error for circuit artifact lookup and integrity failures."""


class CircuitArtifactNotFoundError(CircuitArtifactError):
    """No published artifact bundle matches the requested identity."""


class CircuitArtifactAmbiguousError(CircuitArtifactError):
    """More than one setup exists and the caller did not select one."""


class CircuitArtifactIntegrityError(CircuitArtifactError):
    """An artifact bundle is incomplete, unsafe or fails its hash checks."""


class CircuitArtifactRole(StrEnum):
    PROVER = "PROVER"
    VERIFIER = "VERIFIER"
    BUILDER = "BUILDER"


@dataclass(frozen=True, slots=True)
class CircuitArtifactPaths:
    """Resolved physical paths; optional files depend on the consumer role."""

    bundle_dir: Path
    manifest: Path
    circuit_source: Path
    r1cs: Path
    wasm: Path
    symbols: Path
    witness_generator: Path
    proving_key: Path
    verification_key: Path


@dataclass(frozen=True, slots=True)
class ResolvedCircuitArtifacts:
    manifest: CircuitArtifactManifest
    paths: CircuitArtifactPaths


class CircuitArtifactManager:
    """Resolve exact published bundles and verify their local integrity.

    Layout:
      root/<circuit_id>/<setup_id>/
        manifest.json
        source/engram_shard_post_main.circom
        compile/engram_shard_post_main.r1cs
        compile/engram_shard_post_main_js/engram_shard_post_main.wasm
        compile/engram_shard_post_main_js/generate_witness.js
        compile/engram_shard_post_main.sym
        groth16/proving_key.zkey
        groth16/verification_key.json

    The manager never compiles circuits or performs trusted setup.
    """

    def __init__(
        self,
        artifact_root: str | Path,
        *,
        role: CircuitArtifactRole,
        verify_hashes: bool = True,
    ) -> None:
        self._root = Path(artifact_root).expanduser().resolve()
        self._role = CircuitArtifactRole(role)
        self._verify_hashes = verify_hashes

    @property
    def artifact_root(self) -> Path:
        return self._root

    @property
    def role(self) -> CircuitArtifactRole:
        return self._role

    def resolve(
        self,
        circuit: ShardPoStCircuitConfig,
        *,
        setup_id: str | None = None,
    ) -> ResolvedCircuitArtifacts:
        if not isinstance(circuit, ShardPoStCircuitConfig):
            raise CircuitArtifactError("circuit must be ShardPoStCircuitConfig")
        circuit_dir = self._safe_child(self._root, circuit.circuit_id)
        if not circuit_dir.is_dir():
            raise CircuitArtifactNotFoundError(
                f"no published artifacts for circuit {circuit.circuit_id}"
            )
        if setup_id is None:
            candidates = sorted(
                child.name for child in circuit_dir.iterdir()
                if child.is_dir() and not child.is_symlink()
            )
            if not candidates:
                raise CircuitArtifactNotFoundError(
                    f"no setup artifacts for circuit {circuit.circuit_id}"
                )
            if len(candidates) > 1:
                raise CircuitArtifactAmbiguousError(
                    "multiple setup bundles exist; setup_id must be selected explicitly"
                )
            setup_id = candidates[0]
        bundle_dir = self._safe_child(circuit_dir, setup_id)
        artifact_id = self._read_artifact_id(bundle_dir / "manifest.json")
        if artifact_id.circuit_id != circuit.circuit_id:
            raise CircuitArtifactIntegrityError("manifest circuit_id mismatch")
        return self.resolve_by_id(artifact_id, expected_circuit=circuit)

    def resolve_by_id(
        self,
        artifact_id: CircuitArtifactId,
        *,
        expected_circuit: ShardPoStCircuitConfig | None = None,
    ) -> ResolvedCircuitArtifacts:
        if not isinstance(artifact_id, CircuitArtifactId):
            raise CircuitArtifactError("artifact_id must be CircuitArtifactId")
        circuit_dir = self._safe_child(self._root, artifact_id.circuit_id)
        bundle_dir = self._safe_child(circuit_dir, artifact_id.setup_id)
        manifest_path = bundle_dir / "manifest.json"
        if not bundle_dir.is_dir() or not manifest_path.is_file():
            raise CircuitArtifactNotFoundError(
                f"artifact bundle not found: {artifact_id.circuit_id}/{artifact_id.setup_id}"
            )
        self._reject_symlink_tree(bundle_dir)
        try:
            raw = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest = CircuitArtifactManifest.from_dict(raw)
        except CircuitArtifactError:
            raise
        except Exception as exc:
            raise CircuitArtifactIntegrityError("cannot read artifact manifest") from exc

        if manifest.artifact_id != artifact_id:
            raise CircuitArtifactIntegrityError("manifest artifact identity mismatch")
        if expected_circuit is not None and manifest.circuit != expected_circuit:
            raise CircuitArtifactIntegrityError("manifest circuit config mismatch")

        paths = CircuitArtifactPaths(
            bundle_dir=bundle_dir,
            manifest=manifest_path,
            circuit_source=bundle_dir / "source" / "engram_shard_post_main.circom",
            r1cs=bundle_dir / "compile" / "engram_shard_post_main.r1cs",
            wasm=bundle_dir / "compile" / "engram_shard_post_main_js" / "engram_shard_post_main.wasm",
            symbols=bundle_dir / "compile" / "engram_shard_post_main.sym",
            witness_generator=bundle_dir / "compile" / "engram_shard_post_main_js" / "generate_witness.js",
            proving_key=bundle_dir / "groth16" / "proving_key.zkey",
            verification_key=bundle_dir / "groth16" / "verification_key.json",
        )
        self._validate_required_files(paths)
        if self._verify_hashes:
            self._validate_hashes(manifest, paths)
            self._validate_powers_of_tau_provenance(bundle_dir, manifest)
        return ResolvedCircuitArtifacts(manifest=manifest, paths=paths)

    def validate(self, manifest: CircuitArtifactManifest) -> None:
        """Validate the exact bundle represented by a manifest."""
        if not isinstance(manifest, CircuitArtifactManifest):
            raise CircuitArtifactError("manifest must be CircuitArtifactManifest")
        self.resolve_by_id(manifest.artifact_id, expected_circuit=manifest.circuit)

    def _validate_required_files(self, paths: CircuitArtifactPaths) -> None:
        common = [paths.manifest]
        if self._role in (CircuitArtifactRole.PROVER, CircuitArtifactRole.BUILDER):
            common.extend([paths.r1cs, paths.wasm, paths.proving_key])
            if self._role is CircuitArtifactRole.PROVER:
                common.append(paths.witness_generator)
        if self._role in (CircuitArtifactRole.VERIFIER, CircuitArtifactRole.BUILDER):
            common.append(paths.verification_key)
        if self._role is CircuitArtifactRole.BUILDER:
            common.extend([paths.circuit_source, paths.r1cs])
        for path in common:
            if not path.is_file() or path.is_symlink():
                raise CircuitArtifactIntegrityError(
                    f"required artifact file is missing or unsafe: {path.name}"
                )

    def _validate_hashes(
        self,
        manifest: CircuitArtifactManifest,
        paths: CircuitArtifactPaths,
    ) -> None:
        checks = {
            "source_hash": (paths.circuit_source, manifest.artifact_id.source_hash),
            "r1cs_hash": (paths.r1cs, manifest.artifact_id.r1cs_hash),
            "wasm_hash": (paths.wasm, manifest.wasm_hash),
            "witness_generator_hash": (paths.witness_generator, manifest.witness_generator_hash),
            "proving_key_hash": (paths.proving_key, manifest.proving_key_hash),
            "verification_key_hash": (
                paths.verification_key, manifest.verification_key_hash
            ),
        }
        for field, (path, expected) in checks.items():
            if expected is None:
                # Legacy bundles predate witness-generator hashing. The file is
                # still required for proving, but new builds pin its digest.
                continue
            if not path.is_file():
                # Artifacts not needed by this role may intentionally be absent.
                continue
            actual = self._sha256(path)
            if actual != expected:
                raise CircuitArtifactIntegrityError(f"{field} mismatch for {path.name}")
        if paths.symbols.is_file() and manifest.symbols_hash is not None:
            if self._sha256(paths.symbols) != manifest.symbols_hash:
                raise CircuitArtifactIntegrityError("symbols_hash mismatch")

    @staticmethod
    def _validate_powers_of_tau_provenance(
        bundle_dir: Path,
        manifest: CircuitArtifactManifest,
    ) -> None:
        """Check the optional ceremony provenance document emitted by Builder.

        Older manually assembled bundles may not contain this document; the
        artifact manifest's pinned SHA-256 remains mandatory for those bundles.
        """
        provenance_path = bundle_dir / "powers_of_tau_manifest.json"
        if not provenance_path.exists():
            return
        if provenance_path.is_symlink() or not provenance_path.is_file():
            raise CircuitArtifactIntegrityError("Powers of Tau provenance file is unsafe")
        try:
            from .powers_of_tau import PowersOfTauManifest
            raw = json.loads(provenance_path.read_text(encoding="utf-8"))
            provenance = PowersOfTauManifest(**raw)
        except Exception as exc:
            raise CircuitArtifactIntegrityError(
                "Powers of Tau provenance manifest is malformed"
            ) from exc
        if provenance.sha256 != manifest.powers_of_tau_hash:
            raise CircuitArtifactIntegrityError(
                "Powers of Tau provenance hash does not match artifact manifest"
            )

    @staticmethod
    def _sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        return digest.hexdigest()

    @staticmethod
    def _read_artifact_id(manifest_path: Path) -> CircuitArtifactId:
        if not manifest_path.is_file() or manifest_path.is_symlink():
            raise CircuitArtifactNotFoundError("artifact manifest not found")
        try:
            raw = json.loads(manifest_path.read_text(encoding="utf-8"))
            from .models import CircuitArtifactId
            return CircuitArtifactId(**raw["artifact_id"])
        except Exception as exc:
            raise CircuitArtifactIntegrityError("cannot identify artifact manifest") from exc

    @staticmethod
    def _safe_child(parent: Path, name: str) -> Path:
        if not isinstance(name, str) or not name or name in (".", ".."):
            raise CircuitArtifactError("invalid artifact path component")
        if Path(name).name != name or "/" in name or "\\" in name:
            raise CircuitArtifactError("artifact path component must be a single name")
        candidate = parent / name
        if candidate.exists() and candidate.is_symlink():
            raise CircuitArtifactIntegrityError("symlink artifact paths are not allowed")
        return candidate

    @staticmethod
    def _reject_symlink_tree(root: Path) -> None:
        if root.is_symlink():
            raise CircuitArtifactIntegrityError("artifact bundle cannot be a symlink")
        for path in root.rglob("*"):
            if path.is_symlink():
                raise CircuitArtifactIntegrityError(
                    f"symlink found inside artifact bundle: {path.name}"
                )
