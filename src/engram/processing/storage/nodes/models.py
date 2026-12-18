"""Immutable request and result models for storage-node interactions."""

from __future__ import annotations

from dataclasses import dataclass

from engram.processing.artifacts._validation import (
    require_bytes,
    require_non_empty_string,
    require_non_negative_int,
    require_positive_int,
    require_sha256,
)
from engram.processing.exceptions import InvalidArtifactError


@dataclass(frozen=True, slots=True)
class NodeIdentity:
    """Stable identity of a storage node."""

    node_id: str

    def __post_init__(self) -> None:
        require_non_empty_string("node_id", self.node_id)


@dataclass(frozen=True, slots=True)
class StoreShardRequest:
    """Shard and placement context sent from the network to a node."""

    placement_id: str
    generation_id: str
    shard_index: int
    shard_hash: str
    shard_size: int
    storage_locator: str
    shard_data: bytes

    def __post_init__(self) -> None:
        for name in ("placement_id", "generation_id", "storage_locator"):
            require_non_empty_string(name, getattr(self, name))
        require_non_negative_int("shard_index", self.shard_index)
        require_sha256("shard_hash", self.shard_hash)
        require_positive_int("shard_size", self.shard_size)
        require_bytes("shard_data", self.shard_data)
        if len(self.shard_data) != self.shard_size:
            raise InvalidArtifactError("shard_data length does not match shard_size")


@dataclass(frozen=True, slots=True)
class StoreShardResult:
    """Node-signed acknowledgement; ``issued_at`` is Unix milliseconds."""

    node_id: str
    placement_id: str
    generation_id: str
    shard_index: int
    storage_locator: str
    shard_hash: str
    stored_size: int
    issued_at: int
    signature: bytes

    def __post_init__(self) -> None:
        for name in (
            "node_id", "placement_id", "generation_id", "storage_locator"
        ):
            require_non_empty_string(name, getattr(self, name))
        require_non_negative_int("shard_index", self.shard_index)
        require_sha256("shard_hash", self.shard_hash)
        require_positive_int("stored_size", self.stored_size)
        require_non_negative_int("issued_at", self.issued_at)
        require_bytes("signature", self.signature)
        if not self.signature:
            raise InvalidArtifactError("signature must be non-empty bytes")


@dataclass(frozen=True, slots=True)
class ReadShardRequest:
    """Address of a shard to read from a node."""

    generation_id: str
    shard_index: int
    storage_locator: str

    def __post_init__(self) -> None:
        require_non_empty_string("generation_id", self.generation_id)
        require_non_negative_int("shard_index", self.shard_index)
        require_non_empty_string("storage_locator", self.storage_locator)


@dataclass(frozen=True, slots=True)
class ReadShardResult:
    """Shard bytes read back from a storage node."""

    node_id: str
    generation_id: str
    shard_index: int
    shard_data: bytes

    def __post_init__(self) -> None:
        require_non_empty_string("node_id", self.node_id)
        require_non_empty_string("generation_id", self.generation_id)
        require_non_negative_int("shard_index", self.shard_index)
        require_bytes("shard_data", self.shard_data)
        if not self.shard_data:
            raise InvalidArtifactError("shard_data must not be empty")
