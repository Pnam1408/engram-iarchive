"""Immutable data contracts for storage challenges and responses."""

from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Mapping

from engram.processing.exceptions import InvalidArtifactError
from engram.commitment.shard_merkle.hashing import FIELD_MODULUS


def _require_non_empty_string(name: str, value: object) -> None:
    if not isinstance(value, str) or not value:
        raise InvalidArtifactError(f"{name} must be a non-empty string")


def _require_non_negative_int(name: str, value: object) -> None:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise InvalidArtifactError(f"{name} must be a non-negative integer")


def _require_field_element(name: str, value: object) -> None:
    if type(value) is not int or not 0 <= value < FIELD_MODULUS:
        raise InvalidArtifactError(f"{name} must be a BN254 scalar field element")


def _require_decimal_field_element(name: str, value: object) -> None:
    if not isinstance(value, str) or not value or not value.isdecimal():
        raise InvalidArtifactError(f"{name} must be a canonical decimal field element")
    if len(value) > 1 and value.startswith("0"):
        raise InvalidArtifactError(f"{name} must not contain leading zeroes")
    if int(value) >= FIELD_MODULUS:
        raise InvalidArtifactError(f"{name} is outside the BN254 scalar field")


def _require_mapping(name: str, value: object) -> None:
    if not isinstance(value, Mapping) or not value:
        raise InvalidArtifactError(f"{name} must be a non-empty mapping")
    if any(not isinstance(key, str) or not key for key in value):
        raise InvalidArtifactError(f"{name} keys must be non-empty strings")


@dataclass(frozen=True, slots=True)
class StorageChallenge:
    """Network-issued challenge identifying one committed shard segment.

    ``global_root`` is the canonical base-10 representation of a BN254 field
    element. ``issued_at`` is a Unix timestamp in milliseconds (unix_ms).
    """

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
        for name in ("challenge_id", "node_id", "generation_id", "block_id"):
            _require_non_empty_string(name, getattr(self, name))
        _require_decimal_field_element("global_root", self.global_root)
        for name in ("epoch", "shard_index", "chunk_index", "issued_at"):
            _require_non_negative_int(name, getattr(self, name))


@dataclass(frozen=True, slots=True)
class ChallengeResponse:
    """Node response carrying a serialized proof and its signed context.

    The mappings use the JSON-compatible representation expected by the
    selected Groth16 toolchain. Cryptographic verification is deliberately
    performed by the network-side verifier, not by the storage node protocol.
    ``issued_at`` is a Unix timestamp in milliseconds (unix_ms).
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


@dataclass(frozen=True, slots=True)
class NodeCommitmentContext:
    """Global-tree inclusion material supplied by the Network to one node.

    The node uses ``shard_root`` as the expected result when rebuilding the
    local shard Merkle tree. ``shard_path`` proves that root at ``shard_index``
    under ``global_root``. The node must still derive its chunk value and
    chunk-level Merkle path from the shard bytes it actually reads.
    """

    generation_id: str
    global_root: int
    shard_index: int
    shard_count: int
    shard_root: int
    shard_path: tuple[int, ...]
    protocol: str

    def __post_init__(self) -> None:
        _require_non_empty_string("generation_id", self.generation_id)
        _require_non_empty_string("protocol", self.protocol)
        _require_field_element("global_root", self.global_root)
        _require_field_element("shard_root", self.shard_root)
        _require_non_negative_int("shard_index", self.shard_index)
        if type(self.shard_count) is not int or self.shard_count <= 0:
            raise InvalidArtifactError("shard_count must be a positive integer")
        if self.shard_index >= self.shard_count:
            raise InvalidArtifactError("shard_index must be smaller than shard_count")
        if not isinstance(self.shard_path, tuple):
            raise InvalidArtifactError("shard_path must be a tuple")
        expected_depth = (self.shard_count - 1).bit_length()
        if len(self.shard_path) != expected_depth:
            raise InvalidArtifactError(
                "shard_path length does not match the global tree depth"
            )
        for index, sibling in enumerate(self.shard_path):
            _require_field_element(f"shard_path[{index}]", sibling)


@dataclass(frozen=True, slots=True)
class StorageChallengeEnvelope:
    """A challenge paired with the Global Merkle proof material for its shard."""

    challenge: StorageChallenge
    commitment_context: NodeCommitmentContext

    def __post_init__(self) -> None:
        if not isinstance(self.challenge, StorageChallenge):
            raise InvalidArtifactError("challenge must be a StorageChallenge")
        if not isinstance(self.commitment_context, NodeCommitmentContext):
            raise InvalidArtifactError(
                "commitment_context must be a NodeCommitmentContext"
            )
        expected = (
            (
                "generation_id",
                self.challenge.generation_id,
                self.commitment_context.generation_id,
            ),
            (
                "global_root",
                int(self.challenge.global_root),
                self.commitment_context.global_root,
            ),
            (
                "shard_index",
                self.challenge.shard_index,
                self.commitment_context.shard_index,
            ),
        )
        for field, challenge_value, context_value in expected:
            if challenge_value != context_value:
                raise InvalidArtifactError(
                    f"commitment context {field} does not match the challenge"
                )
