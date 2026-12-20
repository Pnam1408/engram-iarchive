"""Independent Network-side Groth16 verification for Shard PoSt responses."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import re
import subprocess
import tempfile
import threading
from typing import Any, Callable
from unittest import result

from engram.challenge.models import ChallengeResponse, StorageChallenge
from .artifacts import (
    CircuitArtifactManager,
    CircuitArtifactRole,
    ResolvedCircuitArtifacts,
)
from .models import (
    Groth16Proof,
    ShardPoStCircuitConfig,
    ShardPoStPublicInputs,
)


class ShardPoStVerifierError(RuntimeError):
    """Artifact, response validation or Groth16 verification execution failure."""


@dataclass(frozen=True, slots=True)
class ShardPoStVerifierToolchain:
    """Executable configuration for the independent snarkjs verifier."""

    snarkjs: str = "snarkjs"
    node_modules: Path = Path("node_modules")


class ShardPoStVerifier:
    """Verify a node response against the network-issued challenge.

    This verifies only the Groth16 statement. Authentication of ``response.node_id``
    and freshness/replay policy remain separate protocol responsibilities.
    """

    def __init__(
        self,
        artifact_manager: CircuitArtifactManager,
        *,
        circuit: ShardPoStCircuitConfig,
        setup_id: str,
        toolchain: ShardPoStVerifierToolchain = ShardPoStVerifierToolchain(),
        work_root: str | Path | None = None,
        runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    ) -> None:
        if not isinstance(artifact_manager, CircuitArtifactManager):
            raise TypeError("artifact_manager must be a CircuitArtifactManager")
        if artifact_manager.role is not CircuitArtifactRole.VERIFIER:
            raise ValueError("artifact_manager must use CircuitArtifactRole.VERIFIER")
        if not isinstance(circuit, ShardPoStCircuitConfig):
            raise TypeError("circuit must be a ShardPoStCircuitConfig")
        if not isinstance(toolchain, ShardPoStVerifierToolchain):
            raise TypeError("toolchain must be a ShardPoStVerifierToolchain")
        if not isinstance(setup_id, str) or not setup_id:
            raise ValueError("setup_id must be a non-empty string")

        self._artifacts = artifact_manager
        self._circuit = circuit
        self._setup_id = setup_id
        self._toolchain = toolchain
        self._work_root = Path(work_root).expanduser().resolve() if work_root else None
        self._runner = runner or subprocess.run
        self._resolved: ResolvedCircuitArtifacts | None = None
        self._resolve_lock = threading.RLock()

    def verify(
        self,
        challenge: StorageChallenge,
        response: ChallengeResponse,
    ) -> bool:
        """Return True only when the proof verifies for this exact challenge.

        A well-formed but cryptographically invalid proof returns False.
        Malformed/mismatched responses and verifier infrastructure failures raise
        ``ShardPoStVerifierError``.
        """
        if not isinstance(challenge, StorageChallenge):
            raise TypeError("challenge must be a StorageChallenge")
        if not isinstance(response, ChallengeResponse):
            raise TypeError("response must be a ChallengeResponse")

        try:
            expected = self._validate_response_binding(challenge, response)
            resolved = self._resolve_artifacts()
            if self._work_root is not None:
                self._work_root.mkdir(parents=True, exist_ok=True)

            with tempfile.TemporaryDirectory(
                prefix="engram-shard-post-verify-",
                dir=str(self._work_root) if self._work_root is not None else None,
            ) as temporary:
                work_dir = Path(temporary)
                public_path = work_dir / "public.json"
                proof_path = work_dir / "proof.json"
                public_path.write_text(
                    json.dumps(expected.to_snarkjs_signals(), separators=(",", ":"))
                    + "\n",
                    encoding="utf-8",
                )
                proof_path.write_text(
                    json.dumps(
                        response.proof,
                        sort_keys=True,
                        separators=(",", ":"),
                        allow_nan=False,
                    )
                    + "\n",
                    encoding="utf-8",
                )
                result = self._run(
                    [
                        self._toolchain.snarkjs,
                        "groth16",
                        "verify",
                        str(resolved.paths.verification_key),
                        str(public_path),
                        str(proof_path),
                    ],
                    cwd=work_dir,
                )
                stdout = result.stdout or ""
                stderr = result.stderr or ""
                output = stdout + "\n" + stderr

                # Remove ANSI terminal escape sequences, if any.
                output = re.sub(r"\x1b\[[0-9;]*m", "", output)

                lines = [line.strip() for line in output.splitlines()]

                if any(line.endswith("snarkJS: OK!") for line in lines):
                    return True

                if any(line.endswith("snarkJS: Invalid proof") for line in lines):
                    return False

                raise ShardPoStVerifierError(
                    f"unrecognized snarkjs verification output: {output!r}"
                )

        except ShardPoStVerifierError:
            raise
        except Exception as exc:
            raise ShardPoStVerifierError(
                "failed to verify Shard PoSt response"
            ) from exc

    def _validate_response_binding(
        self,
        challenge: StorageChallenge,
        response: ChallengeResponse,
    ) -> ShardPoStPublicInputs:
        bindings = (
            ("node_id", challenge.node_id, response.node_id),
            ("challenge_id", challenge.challenge_id, response.challenge_id),
            ("generation_id", challenge.generation_id, response.generation_id),
            ("shard_index", challenge.shard_index, response.shard_index),
            ("chunk_index", challenge.chunk_index, response.chunk_index),
        )
        for name, expected, actual in bindings:
            if expected != actual:
                raise ShardPoStVerifierError(
                    f"challenge response {name} does not match issued challenge"
                )

        if challenge.shard_index >= self._circuit.n_shards:
            raise ShardPoStVerifierError(
                "challenge shard_index is outside circuit dimensions"
            )
        if challenge.chunk_index >= self._circuit.n_chunks:
            raise ShardPoStVerifierError(
                "challenge chunk_index is outside circuit dimensions"
            )

        expected = ShardPoStPublicInputs(
            global_root=int(challenge.global_root),
            shard_index=challenge.shard_index,
            chunk_index=challenge.chunk_index,
        )
        actual = self._parse_public_inputs(response.public_inputs)
        if actual != expected:
            raise ShardPoStVerifierError(
                "response public inputs do not match the network-issued challenge"
            )
        # Validate the proof schema before handing untrusted JSON to snarkjs.
        Groth16Proof.from_snarkjs_dict(dict(response.proof))
        return expected

    @staticmethod
    def _parse_public_inputs(data: Any) -> ShardPoStPublicInputs:
        if not isinstance(data, dict) or set(data) != {
            "globalRoot",
            "shardIndex",
            "chunkIndex",
        }:
            raise ShardPoStVerifierError(
                "response public_inputs have an invalid schema"
            )
        values = [data["globalRoot"], data["shardIndex"], data["chunkIndex"]]
        if any(
            not isinstance(value, str)
            or not value.isdecimal()
            or (len(value) > 1 and value.startswith("0"))
            for value in values
        ):
            raise ShardPoStVerifierError(
                "response public_inputs must be canonical decimal strings"
            )
        try:
            return ShardPoStPublicInputs(
                global_root=int(values[0]),
                shard_index=int(values[1]),
                chunk_index=int(values[2]),
            )
        except Exception as exc:
            raise ShardPoStVerifierError("response public_inputs are invalid") from exc

    def _resolve_artifacts(self) -> ResolvedCircuitArtifacts:
        with self._resolve_lock:
            if self._resolved is None:
                try:
                    self._resolved = self._artifacts.resolve(
                        self._circuit, setup_id=self._setup_id
                    )
                except Exception as exc:
                    raise ShardPoStVerifierError(
                        "cannot resolve trusted verification artifacts"
                    ) from exc
            return self._resolved

    def _run(
        self, command: list[str], *, cwd: Path
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        local_bin = self._toolchain.node_modules.expanduser().resolve() / ".bin"
        env["PATH"] = str(local_bin) + os.pathsep + env.get("PATH", "")
        try:
            return self._runner(
                command,
                cwd=cwd,
                env=env,
                text=True,
                check=True,
                capture_output=True,
            )
        except subprocess.CalledProcessError as exc:
            output = (exc.stdout or "") + "\n" + (exc.stderr or "")
            # A cryptographically invalid proof is normally reported by snarkjs
            # as a failed verification command. Treat that as False; other
            # command failures are infrastructure errors.
            if (
                "invalid proof" in output.lower()
                or "verification failed" in output.lower()
            ):
                return subprocess.CompletedProcess(command, 0, output, "")
            raise ShardPoStVerifierError(
                f"snarkjs verification command failed: {output[-4000:]}"
            ) from exc
        except OSError as exc:
            raise ShardPoStVerifierError(
                f"cannot execute verification tool: {self._toolchain.snarkjs}"
            ) from exc
