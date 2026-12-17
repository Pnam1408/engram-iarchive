"""Immutable data contracts for storage challenges and responses."""

from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Mapping

from engram.processing.exceptions import InvalidArtifactError


def _require_non_empty_string(name: str, value: object) -> None:
    if not isinstance(value, str) or not value:
        raise InvalidArtifactError(f"{name} must be a non-empty string")


def _require_non_negative_int(name: str, value: object) -> None:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise InvalidArtifactError(f"{name} must be a non-negative integer")


def _require_mapping(name: str, value: object) -> None:
    if not isinstance(value, Mapping) or not value:
        raise InvalidArtifactError(f"{name} must be a non-empty mapping")
    if any(not isinstance(key, str) or not key for key in value):
        raise InvalidArtifactError(f"{name} keys must be non-empty strings")


@dataclass(frozen=True, slots=True)
class StorageChallenge:
    """Network-issued challenge identifying one committed shard segment."""

    challenge_id: str
    node_id: str
    generation_id: str
    global_root: str
    epoch: int
    block_id: str
    shard_index: int
    chunk_index: int
    issued_at: int

    def __post_init__(self) -> None:
        for name in (
            "challenge_id",
            "node_id",
            "generation_id",
            "global_root",
            "block_id",
        ):
            _require_non_empty_string(name, getattr(self, name))
        for name in ("epoch", "shard_index", "chunk_index", "issued_at"):
            _require_non_negative_int(name, getattr(self, name))


@dataclass(frozen=True, slots=True)
class ChallengeResponse:
    """Node response carrying a serialized proof and its signed context.

    The mappings use the JSON-compatible representation expected by the
    selected Groth16 toolchain. Cryptographic verification is deliberately
    performed by the network-side verifier, not by the storage node protocol.
    """

    node_id: str
    challenge_id: str
    generation_id: str
    shard_index: int
    chunk_index: int
    public_inputs: Mapping[str, object]
    proof: Mapping[str, object]
    issued_at: int
    signature: bytes

    def __post_init__(self) -> None:
        for name in ("node_id", "challenge_id", "generation_id"):
            _require_non_empty_string(name, getattr(self, name))
        for name in ("shard_index", "chunk_index", "issued_at"):
            _require_non_negative_int(name, getattr(self, name))
        _require_mapping("public_inputs", self.public_inputs)
        _require_mapping("proof", self.proof)
        if not isinstance(self.signature, bytes) or not self.signature:
            raise InvalidArtifactError("signature must be non-empty bytes")
