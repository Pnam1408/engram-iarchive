"""Protocols defining the storage-node boundary."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from engram.challenge.models import (
    ChallengeResponse,
    StorageChallengeEnvelope,
)
from engram.zk.shard_post.models import ShardPoStProofResult
from engram.zk.shard_post.witness import ShardPoStWitness
from engram.processing.storage.nodes.models import (
    NodeIdentity,
    ReadShardRequest,
    ReadShardResult,
    StoreShardRequest,
    StoreShardResult,
)


@runtime_checkable
class NodeSigner(Protocol):
    """Signs canonical node statements; verification stays network-side."""

    @property
    def public_key(self) -> bytes:
        """Return the raw 32-byte public key for network-side verification."""
        ...

    def sign(self, payload: bytes) -> bytes:
        """Return a signature over the supplied canonical payload."""
        ...


@runtime_checkable
class ShardPoStProver(Protocol):
    """Creates a proof for a challenge using bytes read from node storage."""

    def prove(
        self,
        witness: ShardPoStWitness,
    ) -> ShardPoStProofResult:
        """Prove the already validated witness in the configured ZK format."""
        ...


@runtime_checkable
class StorageNodeClient(Protocol):
    """Network-facing contract implemented by real and mock storage nodes.

    Implementations must persist and read back a shard before returning its
    acknowledgement. Repeating a store request for the same locator and
    identical bytes must be safe; different bytes at that locator must fail.
    No implementation may access network metadata repositories or mutate
    placement, receipt, or Generation lifecycle state.
    """

    @property
    def identity(self) -> NodeIdentity:
        """Stable identity of this node."""
        ...

    @property
    def public_key(self) -> bytes:
        """Trusted node public key used by the Network verifier."""
        ...

    def store_shard(self, request: StoreShardRequest) -> StoreShardResult:
        """Persist a shard and return a node-signed storage acknowledgement."""
        ...

    def read_shard(self, request: ReadShardRequest) -> ReadShardResult:
        """Read a previously stored shard from durable node storage."""
        ...

    def prove_storage(self, envelope: StorageChallengeEnvelope) -> ChallengeResponse:
        """Produce a signed challenge response using locally stored bytes."""
        ...

    def has_shard(
        self,
        generation_id: str,
        shard_index: int,
        storage_locator: str,
    ) -> bool:
        """Return a local existence check, not a proof of availability."""
        ...
