"""Generate Groth16 proofs for validated Shard PoSt witnesses."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
from typing import Any

from .artifacts import (
    CircuitArtifactManager,
    CircuitArtifactRole,
    ResolvedCircuitArtifacts,
)
from .models import (
    Groth16Proof,
    ShardPoStProofResult,
    ShardPoStPublicInputs,
)
from .witness import ShardPoStWitness


class ShardPoStProverError(RuntimeError):
    """Artifact, witness-calculation or Groth16 proving failure."""


@dataclass(frozen=True, slots=True)
class ShardPoStProverToolchain:
    """Executables used by the local Circom/snarkjs proving pipeline."""

    node: str = "node"
    snarkjs: str = "snarkjs"
    node_modules: Path = Path("node_modules")


class ShardPoStProver:
    """Create a Groth16 proof using one exact, published circuit setup.

    The prover deliberately does not verify the resulting proof. It validates
    the witness against the R1CS, checks that snarkjs returned the exact public
    signals expected by the witness, and leaves cryptographic proof verification
    to the independent Network-side verifier.
    """

    def __init__(
        self,
        artifact_manager: CircuitArtifactManager,
        *,
        setup_id: str,
        toolchain: ShardPoStProverToolchain = ShardPoStProverToolchain(),
        work_root: str | Path | None = None,
    ) -> None:
        if not isinstance(artifact_manager, CircuitArtifactManager):
            raise TypeError("artifact_manager must be a CircuitArtifactManager")
        if artifact_manager.role is not CircuitArtifactRole.PROVER:
            raise ValueError("artifact_manager must use CircuitArtifactRole.PROVER")
        if not isinstance(toolchain, ShardPoStProverToolchain):
            raise TypeError("toolchain must be a ShardPoStProverToolchain")
        if not isinstance(setup_id, str) or not setup_id:
            raise ValueError("setup_id must be a non-empty string")
        self._artifacts = artifact_manager
        self._setup_id = setup_id
        self._toolchain = toolchain
        self._resolved: dict[str, ResolvedCircuitArtifacts] = {}
        self._resolve_lock = threading.RLock()
        self._work_root = (
            Path(work_root).expanduser().resolve() if work_root is not None else None
        )

    def prove(self, witness: ShardPoStWitness) -> ShardPoStProofResult:
        """Generate proof/public inputs for one challenge witness.

        Temporary input, witness and proof files are removed after parsing. The
        returned result contains only immutable, JSON-compatible proof models.
        """
        if not isinstance(witness, ShardPoStWitness):
            raise TypeError("witness must be a ShardPoStWitness")
        try:
            resolved = self._resolve_artifacts(witness)
            self._validate_bundle(resolved)
            expected_public = ShardPoStPublicInputs(
                global_root=witness.global_root,
                shard_index=witness.shard_index,
                chunk_index=witness.chunk_index,
            )
            self._validate_witness_dimensions(witness)

            if self._work_root is not None:
                self._work_root.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(
                prefix="engram-shard-post-",
                dir=str(self._work_root) if self._work_root is not None else None,
            ) as temporary:
                work_dir = Path(temporary)
                input_path = work_dir / "input.json"
                witness_path = work_dir / "witness.wtns"
                proof_path = work_dir / "proof.json"
                public_path = work_dir / "public.json"

                input_path.write_text(
                    json.dumps(
                        witness.to_circom_input(),
                        sort_keys=True,
                        separators=(",", ":"),
                        allow_nan=False,
                    ) + "\n",
                    encoding="utf-8",
                )

                self._run(
                    [
                        self._toolchain.node,
                        str(resolved.paths.witness_generator),
                        str(resolved.paths.wasm),
                        str(input_path),
                        str(witness_path),
                    ],
                    cwd=work_dir,
                )
                if not witness_path.is_file() or witness_path.stat().st_size == 0:
                    raise ShardPoStProverError(
                        "Circom witness calculator did not produce a non-empty witness"
                    )

                self._run(
                    [
                        self._toolchain.snarkjs,
                        "wtns",
                        "check",
                        str(resolved.paths.r1cs),
                        str(witness_path),
                    ],
                    cwd=work_dir,
                )
                self._run(
                    [
                        self._toolchain.snarkjs,
                        "groth16",
                        "prove",
                        str(resolved.paths.proving_key),
                        str(witness_path),
                        str(proof_path),
                        str(public_path),
                    ],
                    cwd=work_dir,
                )

                proof_data = self._read_json_object(proof_path, "Groth16 proof")
                public_data = self._read_json_array(public_path, "public signals")
                public_inputs = ShardPoStPublicInputs.from_snarkjs_signals(
                    public_data
                )
                if public_inputs != expected_public:
                    raise ShardPoStProverError(
                        "snarkjs public signals do not match the challenge witness"
                    )
                proof = Groth16Proof.from_snarkjs_dict(proof_data)

            return ShardPoStProofResult(
                generation_id=witness.generation_id,
                challenge_id=witness.challenge_id,
                artifact_id=resolved.manifest.artifact_id,
                public_inputs=public_inputs,
                proof=proof,
            )
        except ShardPoStProverError:
            raise
        except Exception as exc:
            raise ShardPoStProverError("failed to generate Shard PoSt proof") from exc

    def _resolve_artifacts(self, witness: ShardPoStWitness) -> ResolvedCircuitArtifacts:
        circuit_id = witness.circuit.circuit_id
        with self._resolve_lock:
            resolved = self._resolved.get(circuit_id)
            if resolved is None:
                resolved = self._artifacts.resolve(
                    witness.circuit, setup_id=self._setup_id
                )
                self._resolved[circuit_id] = resolved
            elif resolved.manifest.circuit != witness.circuit:
                raise ShardPoStProverError(
                    "cached artifact circuit configuration does not match witness"
                )
            return resolved

    @staticmethod
    def _validate_bundle(resolved: ResolvedCircuitArtifacts) -> None:
        paths = resolved.paths
        required = (
            paths.r1cs,
            paths.wasm,
            paths.witness_generator,
            paths.proving_key,
        )
        for path in required:
            if not path.is_file() or path.is_symlink():
                raise ShardPoStProverError(
                    f"required proving artifact is missing or unsafe: {path.name}"
                )
        if resolved.manifest.circuit is None:
            raise ShardPoStProverError("artifact manifest has no circuit configuration")

    @staticmethod
    def _validate_witness_dimensions(witness: ShardPoStWitness) -> None:
        circuit = witness.circuit
        if not 0 <= witness.shard_index < circuit.n_shards:
            raise ShardPoStProverError("witness shard_index is outside circuit dimensions")
        if not 0 <= witness.chunk_index < circuit.n_chunks:
            raise ShardPoStProverError("witness chunk_index is outside circuit dimensions")
        if len(witness.chunk_path) != circuit.chunk_depth:
            raise ShardPoStProverError("witness chunk_path depth does not match circuit")
        if len(witness.shard_path) != circuit.shard_depth:
            raise ShardPoStProverError("witness shard_path depth does not match circuit")

    @staticmethod
    def _read_json_object(path: Path, description: str) -> dict[str, Any]:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ShardPoStProverError(f"cannot read {description} JSON") from exc
        if not isinstance(value, dict):
            raise ShardPoStProverError(f"{description} JSON must be an object")
        return value

    @staticmethod
    def _read_json_array(path: Path, description: str) -> list[str]:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ShardPoStProverError(f"cannot read {description} JSON") from exc
        if not isinstance(value, list):
            raise ShardPoStProverError(f"{description} JSON must be an array")
        return value

    def _run(self, command: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        local_bin = self._toolchain.node_modules.expanduser().resolve() / ".bin"
        env["PATH"] = str(local_bin) + os.pathsep + env.get("PATH", "")
        try:
            return subprocess.run(
                command,
                cwd=cwd,
                env=env,
                text=True,
                check=True,
                capture_output=True,
            )
        except subprocess.CalledProcessError as exc:
            detail = (exc.stdout or "") + "\n" + (exc.stderr or "")
            raise ShardPoStProverError(
                f"command failed ({Path(command[0]).name}): {detail[-4000:]}"
            ) from exc
        except OSError as exc:
            raise ShardPoStProverError(
                f"cannot execute proving tool: {command[0]}"
            ) from exc
