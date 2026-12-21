"""Ports consumed by the shard distribution application service.

The distribution service coordinates these ports but does not let storage
nodes access metadata repositories or mutate network-side lifecycle state.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from engram.challenge.models import ChallengeResponse, StorageChallenge, StorageChallengeEnvelope
from engram.metadata.physical.models import (
    Generation,
    GenerationShard,
    ShardPlacement,
    StorageReceipt,
)
from engram.processing.storage.nodes.base import StorageNodeClient
from engram.processing.storage.nodes.models import StoreShardResult

from .models import NodeSelectionRequest


@runtime_checkable
class DistributionGenerationReaderPort(Protocol):
    """Read immutable Generation and shard metadata needed for distribution."""

    def get_generation(self, generation_id: str) -> Generation | None:
        ...

    def get_shard(self, generation_id: str, shard_index: int) -> GenerationShard | None:
        ...

    def list_shards(self, generation_id: str) -> tuple[GenerationShard, ...]:
        ...


@runtime_checkable
class EncodedShardReaderPort(Protocol):
    """Read and integrity-check locally persisted encoded shard bytes."""

    def read_shard(self, generation_id: str, shard_index: int) -> bytes:
        ...


@runtime_checkable
class StorageNodeDirectoryPort(Protocol):
    """Select eligible nodes and resolve existing node identities on resume."""

    def select_node(self, request: NodeSelectionRequest) -> StorageNodeClient:
        ...

    def get_node(self, node_id: str) -> StorageNodeClient | None:
        ...


@runtime_checkable
class StorageChallengeIssuerPort(Protocol):
    """Build a fresh challenge envelope for a stored Placement."""

    def issue(
        self,
        placement: ShardPlacement,
        shard: GenerationShard,
    ) -> StorageChallengeEnvelope:
        ...


@runtime_checkable
class StorageReceiptVerifierPort(Protocol):
    """Authenticate node ACKs and challenge responses without persisting them."""

    def verify_storage_ack(
        self,
        placement: ShardPlacement,
        shard: GenerationShard,
        acknowledgement: StoreShardResult,
    ) -> StorageReceipt:
        ...

    def verify_storage_challenge_response(
        self,
        placement: ShardPlacement,
        shard: GenerationShard,
        challenge: StorageChallenge,
        response: ChallengeResponse,
    ) -> StorageReceipt:
        ...


@runtime_checkable
class ShardPlacementReaderPort(Protocol):
    """Read persisted placements to make distribution idempotent/resumable."""

    def get(self, placement_id: str) -> ShardPlacement | None:
        ...

    def list_for_shard(
        self,
        generation_id: str,
        shard_index: int,
    ) -> tuple[ShardPlacement, ...]:
        ...


@runtime_checkable
class ShardPlacementWriterPort(Protocol):
    """Atomic metadata operations around Placement and Receipt persistence.

    Implementations must commit each receipt and its corresponding Placement
    transition in the same MetadataBatch. They own batch creation/commit; the
    distribution service must never stage half of that invariant itself.
    """

    def register_pending(self, placement: ShardPlacement) -> ShardPlacement:
        ...

    def mark_stored(self, placement: ShardPlacement, receipt: StorageReceipt) -> ShardPlacement:
        ...

    def mark_verified(self, placement: ShardPlacement, receipt: StorageReceipt) -> ShardPlacement:
        ...

    def mark_failed(self, placement: ShardPlacement) -> ShardPlacement:
        ...


@runtime_checkable
class GenerationDistributionLifecyclePort(Protocol):
    """Apply the Generation transition into the distribution phase."""

    def start_storing(
        self, generation_id: str, expected_updated_at: int
    ) -> Generation:
        ...
