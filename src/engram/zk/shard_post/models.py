"""Immutable models shared by shard PoSt witness, artifact and proof layers."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
import hashlib
import json
import re
from typing import Any

from engram.commitment.shard_merkle.hashing import CHUNK_BYTES, FIELD_MODULUS
from engram.processing.exceptions import InvalidArtifactError

SHARD_POST_PROTOCOL = "ENGRAM-SHARD-POST/1"
PUBLIC_INPUT_NAMES = ("globalRoot", "shardIndex", "chunkIndex")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _require_int(name: str, value: object, *, minimum: int = 0) -> None:
    if type(value) is not int or value < minimum:
        raise InvalidArtifactError(f"{name} must be an integer >= {minimum}")


def _require_non_empty(name: str, value: object) -> None:
    if not isinstance(value, str) or not value:
        raise InvalidArtifactError(f"{name} must be a non-empty string")


def _require_decimal_string(name: str, value: object) -> None:
    if not isinstance(value, str) or not value.isdecimal():
        raise InvalidArtifactError(f"{name} must be a decimal string")


def _require_sha256(name: str, value: object) -> None:
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        raise InvalidArtifactError(f"{name} must be a lowercase SHA-256 hex digest")


class ShardPoStCircuitConfigError(InvalidArtifactError):
    """Circuit dimensions cannot be represented by the current Circom template."""


@dataclass(frozen=True, slots=True)
class ShardPoStCircuitConfig:
    """Compile-time dimensions of one EngramShardPoSt circuit."""

    n_shards: int
    shard_bytes_len: int
    n_chunks: int
    chunk_depth: int
    shard_depth: int
    protocol: str = SHARD_POST_PROTOCOL

    def __post_init__(self) -> None:
        for name in ("n_shards", "shard_bytes_len", "n_chunks", "chunk_depth", "shard_depth"):
            _require_int(name, getattr(self, name), minimum=0)
        _require_non_empty("protocol", self.protocol)
        if self.n_shards < 2:
            raise ShardPoStCircuitConfigError("circuit requires at least 2 shards")
        if self.shard_bytes_len <= CHUNK_BYTES:
            raise ShardPoStCircuitConfigError(f"circuit requires shard_bytes_len > {CHUNK_BYTES}")
        if self.n_chunks < 2:
            raise ShardPoStCircuitConfigError("circuit requires at least 2 chunks")
        expected_chunks = (self.shard_bytes_len + CHUNK_BYTES - 1) // CHUNK_BYTES
        if self.n_chunks != expected_chunks:
            raise ShardPoStCircuitConfigError("n_chunks does not match shard byte length")
        if self.chunk_depth != (self.n_chunks - 1).bit_length():
            raise ShardPoStCircuitConfigError("chunk_depth is inconsistent")
        if self.shard_depth != (self.n_shards - 1).bit_length():
            raise ShardPoStCircuitConfigError("shard_depth is inconsistent")

    def to_canonical_dict(self) -> dict[str, int | str]:
        return {
            "protocol": self.protocol,
            "n_shards": self.n_shards,
            "shard_bytes_len": self.shard_bytes_len,
            "n_chunks": self.n_chunks,
            "chunk_depth": self.chunk_depth,
            "shard_depth": self.shard_depth,
        }

    @property
    def circuit_id(self) -> str:
        encoded = json.dumps(
            self.to_canonical_dict(), sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        digest = hashlib.sha256(encoded).hexdigest()
        return f"engram-shard-post-v1-{digest[:24]}"


@dataclass(frozen=True, slots=True)
class CircuitArtifactId:
    """Identity of one compiled circuit and one Groth16 setup."""

    circuit_id: str
    source_hash: str
    r1cs_hash: str
    setup_id: str

    def __post_init__(self) -> None:
        _require_non_empty("circuit_id", self.circuit_id)
        _require_sha256("source_hash", self.source_hash)
        _require_sha256("r1cs_hash", self.r1cs_hash)
        _require_non_empty("setup_id", self.setup_id)


class CircuitSetupType(StrEnum):
    DEVELOPMENT = "DEVELOPMENT"
    PRODUCTION = "PRODUCTION"


@dataclass(frozen=True, slots=True)
class CircuitArtifactManifest:
    """Integrity and provenance metadata for an immutable artifact bundle."""

    artifact_id: CircuitArtifactId
    circuit: ShardPoStCircuitConfig
    compiler_version: str
    circomlib_version: str
    snarkjs_version: str
    wasm_hash: str
    proving_key_hash: str
    verification_key_hash: str
    powers_of_tau_hash: str
    setup_type: CircuitSetupType
    created_at: int
    public_input_names: tuple[str, ...] = PUBLIC_INPUT_NAMES
    symbols_hash: str | None = None
    witness_generator_hash: str | None = None
    schema_version: int = 1

    def __post_init__(self) -> None:
        if not isinstance(self.artifact_id, CircuitArtifactId):
            raise InvalidArtifactError("artifact_id must be CircuitArtifactId")
        if not isinstance(self.circuit, ShardPoStCircuitConfig):
            raise InvalidArtifactError("circuit must be ShardPoStCircuitConfig")
        if self.artifact_id.circuit_id != self.circuit.circuit_id:
            raise InvalidArtifactError("artifact circuit_id does not match circuit config")
        for name in ("compiler_version", "circomlib_version", "snarkjs_version"):
            _require_non_empty(name, getattr(self, name))
        for name in (
            "wasm_hash", "proving_key_hash", "verification_key_hash",
            "powers_of_tau_hash",
        ):
            _require_sha256(name, getattr(self, name))
        if self.symbols_hash is not None:
            _require_sha256("symbols_hash", self.symbols_hash)
        if self.witness_generator_hash is not None:
            _require_sha256("witness_generator_hash", self.witness_generator_hash)
        if not isinstance(self.setup_type, CircuitSetupType):
            raise InvalidArtifactError("setup_type must be CircuitSetupType")
        _require_int("created_at", self.created_at, minimum=0)
        if self.schema_version != 1:
            raise InvalidArtifactError("unsupported circuit artifact manifest schema")
        if self.public_input_names != PUBLIC_INPUT_NAMES:
            raise InvalidArtifactError(
                "public_input_names must match the ShardPoSt circuit contract"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "artifact_id": {
                "circuit_id": self.artifact_id.circuit_id,
                "source_hash": self.artifact_id.source_hash,
                "r1cs_hash": self.artifact_id.r1cs_hash,
                "setup_id": self.artifact_id.setup_id,
            },
            "circuit": self.circuit.to_canonical_dict(),
            "compiler_version": self.compiler_version,
            "circomlib_version": self.circomlib_version,
            "snarkjs_version": self.snarkjs_version,
            "wasm_hash": self.wasm_hash,
            "symbols_hash": self.symbols_hash,
            "witness_generator_hash": self.witness_generator_hash,
            "proving_key_hash": self.proving_key_hash,
            "verification_key_hash": self.verification_key_hash,
            "powers_of_tau_hash": self.powers_of_tau_hash,
            "setup_type": self.setup_type.value,
            "created_at": self.created_at,
            "public_input_names": list(self.public_input_names),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CircuitArtifactManifest":
        try:
            artifact = data["artifact_id"]
            circuit_data = data["circuit"]
            circuit = ShardPoStCircuitConfig(**circuit_data)
            artifact_id = CircuitArtifactId(**artifact)
            return cls(
                artifact_id=artifact_id,
                circuit=circuit,
                compiler_version=data["compiler_version"],
                circomlib_version=data["circomlib_version"],
                snarkjs_version=data["snarkjs_version"],
                wasm_hash=data["wasm_hash"],
                symbols_hash=data.get("symbols_hash"),
                witness_generator_hash=data.get("witness_generator_hash"),
                proving_key_hash=data["proving_key_hash"],
                verification_key_hash=data["verification_key_hash"],
                powers_of_tau_hash=data["powers_of_tau_hash"],
                setup_type=CircuitSetupType(data["setup_type"]),
                created_at=data["created_at"],
                public_input_names=tuple(data["public_input_names"]),
                schema_version=data["schema_version"],
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise InvalidArtifactError("malformed circuit artifact manifest") from exc


@dataclass(frozen=True, slots=True)
class ShardPoStPublicInputs:
    """Named public signals in the exact circuit contract order."""

    global_root: int
    shard_index: int
    chunk_index: int

    def __post_init__(self) -> None:
        if type(self.global_root) is not int or not 0 <= self.global_root < FIELD_MODULUS:
            raise InvalidArtifactError("global_root must be a BN254 field element")
        _require_int("shard_index", self.shard_index)
        _require_int("chunk_index", self.chunk_index)

    def to_snarkjs_signals(self) -> list[str]:
        return [str(self.global_root), str(self.shard_index), str(self.chunk_index)]

    def to_mapping(self) -> dict[str, str]:
        return {
            "globalRoot": str(self.global_root),
            "shardIndex": str(self.shard_index),
            "chunkIndex": str(self.chunk_index),
        }

    @classmethod
    def from_snarkjs_signals(cls, signals: list[str]) -> "ShardPoStPublicInputs":
        if not isinstance(signals, list) or len(signals) != len(PUBLIC_INPUT_NAMES):
            raise InvalidArtifactError("snarkjs public signals have an invalid shape")
        try:
            if any(not isinstance(value, str) or not value.isdecimal() for value in signals):
                raise ValueError("signals must be decimal strings")
            return cls(
                global_root=int(signals[0]),
                shard_index=int(signals[1]),
                chunk_index=int(signals[2]),
            )
        except (TypeError, ValueError) as exc:
            raise InvalidArtifactError("snarkjs public signals are malformed") from exc


@dataclass(frozen=True, slots=True)
class Groth16Proof:
    """Groth16 proof points in the JSON representation emitted by snarkjs."""

    pi_a: tuple[str, str, str]
    pi_b: tuple[tuple[str, str], tuple[str, str], tuple[str, str]]
    pi_c: tuple[str, str, str]
    protocol: str = "groth16"
    curve: str = "bn128"

    def __post_init__(self) -> None:
        if self.protocol != "groth16":
            raise InvalidArtifactError("unsupported proof protocol")
        if self.curve != "bn128":
            raise InvalidArtifactError("unsupported Groth16 curve")
        if not isinstance(self.pi_a, tuple) or len(self.pi_a) != 3:
            raise InvalidArtifactError("pi_a must contain three coordinates")
        if not isinstance(self.pi_b, tuple) or len(self.pi_b) != 3:
            raise InvalidArtifactError("pi_b must contain three coordinate pairs")
        if not isinstance(self.pi_c, tuple) or len(self.pi_c) != 3:
            raise InvalidArtifactError("pi_c must contain three coordinates")
        for index, value in enumerate(self.pi_a):
            _require_decimal_string(f"pi_a[{index}]", value)
        for row, pair in enumerate(self.pi_b):
            if not isinstance(pair, tuple) or len(pair) != 2:
                raise InvalidArtifactError(f"pi_b[{row}] must contain two coordinates")
            for column, value in enumerate(pair):
                _require_decimal_string(f"pi_b[{row}][{column}]", value)
        for index, value in enumerate(self.pi_c):
            _require_decimal_string(f"pi_c[{index}]", value)

    @classmethod
    def from_snarkjs_dict(cls, data: dict[str, object]) -> "Groth16Proof":
        try:
            return cls(
                protocol=data["protocol"],
                curve=data["curve"],
                pi_a=tuple(data["pi_a"]),
                pi_b=tuple(tuple(row) for row in data["pi_b"]),
                pi_c=tuple(data["pi_c"]),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise InvalidArtifactError("malformed snarkjs Groth16 proof") from exc

    def to_mapping(self) -> dict[str, object]:
        return {
            "protocol": self.protocol,
            "curve": self.curve,
            "pi_a": list(self.pi_a),
            "pi_b": [list(row) for row in self.pi_b],
            "pi_c": list(self.pi_c),
        }


@dataclass(frozen=True, slots=True)
class ShardPoStProofResult:
    """Proof bound to the challenge and exact circuit setup that produced it."""

    generation_id: str
    challenge_id: str
    artifact_id: CircuitArtifactId
    public_inputs: ShardPoStPublicInputs
    proof: Groth16Proof

    def __post_init__(self) -> None:
        _require_non_empty("generation_id", self.generation_id)
        _require_non_empty("challenge_id", self.challenge_id)
        if not isinstance(self.artifact_id, CircuitArtifactId):
            raise InvalidArtifactError("artifact_id must be CircuitArtifactId")
        if not isinstance(self.public_inputs, ShardPoStPublicInputs):
            raise InvalidArtifactError("public_inputs must be ShardPoStPublicInputs")
        if not isinstance(self.proof, Groth16Proof):
            raise InvalidArtifactError("proof must be Groth16Proof")

    def to_challenge_response_fields(self) -> dict[str, object]:
        """Return JSON-compatible proof/public-input fields for protocol signing."""
        return {
            "public_inputs": self.public_inputs.to_mapping(),
            "proof": self.proof.to_mapping(),
        }
