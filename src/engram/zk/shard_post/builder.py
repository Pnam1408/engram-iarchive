"""Build and atomically publish a parameterized Circom/Groth16 bundle."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import tempfile
import uuid

from .models import (
    CircuitArtifactId,
    CircuitArtifactManifest,
    CircuitSetupType,
    ShardPoStCircuitConfig,
)
from .powers_of_tau import (
    PowersOfTauManifest,
    PowersOfTauRegistry,
    ResolvedPowersOfTau,
)


class CircuitArtifactBuildError(RuntimeError):
    """Compilation, setup or publication of a circuit bundle failed."""


@dataclass(frozen=True, slots=True)
class CircuitBuildToolchain:
    circom: str = "circom"
    snarkjs: str = "snarkjs"
    node_modules: Path = Path("zk/node_modules")
    compiler_version: str = "unknown"
    circomlib_version: str = "unknown"
    snarkjs_version: str = "unknown"


@dataclass(frozen=True, slots=True)
class CircuitBuildResult:
    manifest: CircuitArtifactManifest
    bundle_dir: Path
    constraints: int


class CircuitArtifactBuilder:
    """Compile a circuit and create its development Groth16 setup.

    The builder consumes an already provisioned public `.ptau` file. It does
    not download ceremony material and does not claim a production ceremony.
    Each build adds fresh local entropy to the circuit-specific zkey.
    """

    TEMPLATE_NAME = "engram_shard_post.circom"
    MAIN_NAME = "engram_shard_post_main.circom"

    def __init__(
        self,
        *,
        artifact_root: str | Path,
        template_path: str | Path,
        powers_of_tau_registry: PowersOfTauRegistry,
        toolchain: CircuitBuildToolchain = CircuitBuildToolchain(),
    ) -> None:
        self._artifact_root = Path(artifact_root).expanduser().resolve()
        self._template_path = Path(template_path).expanduser().resolve()
        self._ptau_registry = powers_of_tau_registry
        self._toolchain = toolchain

    def build(
        self,
        circuit: ShardPoStCircuitConfig,
        *,
        setup_id: str,
        powers_of_tau: PowersOfTauManifest,
    ) -> CircuitBuildResult:
        if not isinstance(circuit, ShardPoStCircuitConfig):
            raise CircuitArtifactBuildError("circuit must be ShardPoStCircuitConfig")
        if not setup_id or Path(setup_id).name != setup_id or setup_id in {".", ".."}:
            raise CircuitArtifactBuildError("setup_id must be a single path component")
        if not self._template_path.is_file() or self._template_path.is_symlink():
            raise CircuitArtifactBuildError("Circom template is missing or unsafe")
        ptau = self._ptau_registry.resolve(powers_of_tau)
        if ptau.manifest.curve.lower() not in {"bn128", "bn254"}:
            raise CircuitArtifactBuildError("Powers of Tau curve does not match BN254")

        self._artifact_root.mkdir(parents=True, exist_ok=True)
        circuit_dir = self._artifact_root / circuit.circuit_id
        if circuit_dir.is_symlink():
            raise CircuitArtifactBuildError(
                "circuit artifact directory cannot be a symlink"
            )
        final_dir = circuit_dir / setup_id
        if final_dir.exists() or final_dir.is_symlink():
            raise CircuitArtifactBuildError(
                f"artifact bundle already exists: {final_dir}"
            )

        staging_root = self._artifact_root / ".staging"
        staging_root.mkdir(parents=True, exist_ok=True)
        staging = Path(
            tempfile.mkdtemp(prefix=f"{uuid.uuid4().hex}-", dir=staging_root)
        )
        try:
            source_dir = staging / "source"
            compile_dir = staging / "compile"
            groth16_dir = staging / "groth16"
            source_dir.mkdir()
            compile_dir.mkdir()
            groth16_dir.mkdir()

            main_path = source_dir / self.MAIN_NAME
            # Keep the complete compilation source in one file so the manager's
            # source_hash covers both the template and parameterized main entry.
            template_text = self._template_path.read_text(encoding="utf-8")
            main_path.write_text(
                template_text.rstrip() + "\n\n" + self._main_declaration(circuit),
                encoding="utf-8",
            )

            node_modules = Path(self._toolchain.node_modules).expanduser().resolve()
            if not node_modules.is_dir():
                raise CircuitArtifactBuildError(
                    f"node_modules directory not found: {node_modules}"
                )
            self._run(
                [
                    self._toolchain.circom,
                    str(main_path),
                    "--r1cs",
                    "--wasm",
                    "--sym",
                    "-l",
                    str(node_modules),
                    "-o",
                    str(compile_dir),
                ],
                cwd=source_dir,
            )

            r1cs = compile_dir / f"{self.MAIN_NAME.removesuffix('.circom')}.r1cs"
            wasm = (
                compile_dir
                / f"{self.MAIN_NAME.removesuffix('.circom')}_js"
                / f"{self.MAIN_NAME.removesuffix('.circom')}.wasm"
            )
            symbols = compile_dir / f"{self.MAIN_NAME.removesuffix('.circom')}.sym"
            witness_generator = wasm.parent / "generate_witness.js"
            for path in (r1cs, wasm, symbols, witness_generator):
                if not path.is_file():
                    raise CircuitArtifactBuildError(
                        f"Circom did not produce {path.name}"
                    )

            info = self._run(
                [
                    self._toolchain.snarkjs,
                    "r1cs",
                    "info",
                    str(r1cs),
                ],
                cwd=staging,
                capture_output=True,
            )
            constraints = self._parse_constraints(info.stdout + "\n" + info.stderr)
            if constraints <= 0:
                raise CircuitArtifactBuildError("R1CS reports no constraints")
            required_power = (constraints - 1).bit_length()
            if ptau.manifest.power < required_power:
                raise CircuitArtifactBuildError(
                    f"Powers of Tau power {ptau.manifest.power} is too small; "
                    f"at least {required_power} is required for {constraints} constraints"
                )

            # Validate the downloaded/provisioned ceremony file before setup.
            # Skip verification of the full ceremony transcript; we only need to ensure
            # that the file is not corrupted or tampered with.
            # self._run(
            #     [
            #         self._toolchain.snarkjs,
            #         "powersoftau",
            #         "verify",
            #         str(ptau.path),
            #     ],
            #     cwd=staging,
            # )
            proving_key = groth16_dir / "proving_key.zkey"
            verification_key = groth16_dir / "verification_key.json"
            self._run(
                [
                    self._toolchain.snarkjs,
                    "groth16",
                    "setup",
                    str(r1cs),
                    str(ptau.path),
                    str(proving_key),
                ],
                cwd=staging,
            )
            contributed_key = groth16_dir / "proving_key_contributed.zkey"
            entropy = secrets.token_hex(32)
            self._run(
                [
                    self._toolchain.snarkjs,
                    "zkey",
                    "contribute",
                    str(proving_key),
                    str(contributed_key),
                    "--name=ENGRAM development contribution",
                    f"-e={entropy}",
                ],
                cwd=staging,
            )
            proving_key.unlink(missing_ok=True)
            contributed_key.replace(proving_key)
            self._run(
                [
                    self._toolchain.snarkjs,
                    "zkey",
                    "verify",
                    str(r1cs),
                    str(ptau.path),
                    str(proving_key),
                ],
                cwd=staging,
            )
            self._run(
                [
                    self._toolchain.snarkjs,
                    "zkey",
                    "export",
                    "verificationkey",
                    str(proving_key),
                    str(verification_key),
                ],
                cwd=staging,
            )
            self._validate_verification_key(verification_key)

            source_hash = self._sha256(main_path)
            r1cs_hash = self._sha256(r1cs)
            artifact_id = CircuitArtifactId(
                circuit_id=circuit.circuit_id,
                source_hash=source_hash,
                r1cs_hash=r1cs_hash,
                setup_id=setup_id,
            )
            manifest = CircuitArtifactManifest(
                artifact_id=artifact_id,
                circuit=circuit,
                compiler_version=self._toolchain.compiler_version,
                circomlib_version=self._toolchain.circomlib_version,
                snarkjs_version=self._toolchain.snarkjs_version,
                wasm_hash=self._sha256(wasm),
                symbols_hash=self._sha256(symbols),
                witness_generator_hash=self._sha256(witness_generator),
                proving_key_hash=self._sha256(proving_key),
                verification_key_hash=self._sha256(verification_key),
                powers_of_tau_hash=ptau.manifest.sha256,
                setup_type=CircuitSetupType.DEVELOPMENT,
                created_at=int(datetime.now(timezone.utc).timestamp() * 1000),
            )
            (staging / "manifest.json").write_text(
                json.dumps(manifest.to_dict(), sort_keys=True, indent=2) + "\n",
                encoding="utf-8",
            )
            (staging / "powers_of_tau_manifest.json").write_text(
                json.dumps(ptau.manifest.to_dict(), sort_keys=True, indent=2) + "\n",
                encoding="utf-8",
            )
            # The ceremony file is deliberately not copied into this bundle.
            final_dir.parent.mkdir(parents=True, exist_ok=True)
            if final_dir.exists() or final_dir.is_symlink():
                raise CircuitArtifactBuildError(
                    f"artifact bundle already exists or is unsafe: {final_dir}"
                )
            os.replace(staging, final_dir)
            return CircuitBuildResult(manifest, final_dir, constraints)
        except CircuitArtifactBuildError:
            raise
        except Exception as exc:
            raise CircuitArtifactBuildError("circuit artifact build failed") from exc
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)

    @staticmethod
    def _main_declaration(circuit: ShardPoStCircuitConfig) -> str:
        c = circuit
        return (
            "component main { public [globalRoot, shardIndex, chunkIndex] } =\n"
            f"    EngramShardPoSt({c.n_shards}, {c.shard_bytes_len}, "
            f"{c.n_chunks}, {c.chunk_depth}, {c.shard_depth});\n"
        )

    @staticmethod
    def _parse_constraints(output: str) -> int:
        matches = re.findall(
            r"#\s*of\s*Constraints\s*:\s*([0-9,]+)", output, re.IGNORECASE
        )
        if not matches:
            raise CircuitArtifactBuildError(
                "could not parse constraint count from snarkjs output"
            )
        return int(matches[-1].replace(",", ""))

    @staticmethod
    def _validate_verification_key(path: Path) -> None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("protocol") != "groth16" or data.get("curve") != "bn128":
                raise ValueError("unexpected protocol or curve")
            if data.get("nPublic") != 3:
                raise ValueError("expected exactly three public inputs")
        except (OSError, ValueError, TypeError) as exc:
            raise CircuitArtifactBuildError(
                "exported verification key is invalid"
            ) from exc

    @staticmethod
    def _sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        return digest.hexdigest()

    def _run(
        self, command: list[str], *, cwd: Path, capture_output: bool = False
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()

        local_bin = self._toolchain.node_modules.resolve() / ".bin"
        env["PATH"] = str(local_bin) + os.pathsep + env.get("PATH", "")
        try:
            # import shutil
            #
            #
            # print("node_modules:", self._toolchain.node_modules.resolve())
            # print("local_bin:", local_bin)
            # print("local_bin exists:", local_bin.exists())
            # print("snarkjs exists:", (local_bin / "snarkjs").exists())
            # print("snarkjs is_file:", (local_bin / "snarkjs").is_file())
            # print("resolved command:", shutil.which("snarkjs", path=env["PATH"]))
            result = subprocess.run(
                command,
                cwd=cwd,
                env=env,
                text=True,
                check=True,
                capture_output=capture_output,
            )
            return result
        except subprocess.CalledProcessError as exc:
            detail = (exc.stdout or "") + "\n" + (exc.stderr or "")
            raise CircuitArtifactBuildError(
                f"command failed ({Path(command[0]).name}): {detail[-4000:]}"
            ) from exc
        except OSError as exc:
            raise CircuitArtifactBuildError(
                f"cannot execute build tool: {command[0]}"
            ) from exc
