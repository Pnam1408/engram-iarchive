"""Metadata adapters for shard distribution application ports.

These adapters are the only distribution-layer components that own metadata
batches. Domain services continue to stage writes; adapters commit the atomic
unit required by each port operation.
"""

from __future__ import annotations

from engram.metadata.database import MetadataDB
from engram.metadata.physical.models import (
    Generation,
    GenerationStatus,
    PlacementStatus,
    ShardPlacement,
    StorageReceipt,
    GenerationShard,
)
from engram.metadata.physical.services import (
    GenerationLifecycleService,
    GenerationShardService,
    StorageReceiptService,
    ShardPlacementService,
)


class DistributionMetadataAdapterError(RuntimeError):
    """Base error for distribution metadata adapter failures."""


class PlacementConflictError(DistributionMetadataAdapterError):
    """An idempotent retry conflicts with already-persisted metadata."""


class PlacementStateError(DistributionMetadataAdapterError):
    """A Placement is not in a state eligible for the requested operation."""


class GenerationDistributionStateError(DistributionMetadataAdapterError):
    """A Generation cannot enter or resume the distribution phase."""


class MetadataShardPlacementWriter:
    """Implement ``ShardPlacementWriterPort`` with atomic MetadataDB writes.

    Each method creates and commits its own batch. Receipt registration and
    the matching Placement transition are deliberately staged in that same
    batch by ``ShardPlacementService``.
    """

    def __init__(
        self,
        *,
        database: MetadataDB,
        placement_service: ShardPlacementService,
        receipt_service: StorageReceiptService,
    ) -> None:
        for name, value in (
            ("database", database),
            ("placement_service", placement_service),
            ("receipt_service", receipt_service),
        ):
            if value is None:
                raise TypeError(f"{name} is required")
        self._db = database
        self._placements = placement_service
        self._receipts = receipt_service

    def register_pending(self, placement: ShardPlacement) -> ShardPlacement:
        if not isinstance(placement, ShardPlacement):
            raise TypeError("placement must be a ShardPlacement")
        existing = self._placements.get(placement.placement_id)
        if existing is not None:
            if existing != placement:
                raise PlacementConflictError(
                    f"Placement {placement.placement_id!r} already exists with different data"
                )
            return existing
        if placement.status is not PlacementStatus.PENDING:
            raise PlacementStateError("New Placement must start in PENDING state")

        batch = self._db.batch()
        self._placements.register(placement, batch=batch)
        batch.commit()
        persisted = self._placements.get(placement.placement_id)
        if persisted != placement:
            raise DistributionMetadataAdapterError(
                "Placement registration committed but read-after-write validation failed"
            )
        return persisted

    def mark_stored(
        self,
        placement: ShardPlacement,
        receipt: StorageReceipt,
    ) -> ShardPlacement:
        self._validate_pair(placement, receipt)
        current = self._require_current(placement.placement_id)

        if current.status in (PlacementStatus.STORED, PlacementStatus.VERIFIED):
            self._require_same_receipt(receipt)
            return current
        if current.status is not PlacementStatus.PENDING:
            raise PlacementStateError(
                f"Cannot mark Placement {current.placement_id!r} stored from "
                f"{current.status.value!r}"
            )

        batch = self._db.batch()
        updated = self._placements.mark_stored(
            current.placement_id,
            receipt,
            current.updated_at,
            batch=batch,
        )
        batch.commit()
        persisted = self._require_current(current.placement_id)
        if persisted.status not in (PlacementStatus.STORED, PlacementStatus.VERIFIED):
            raise DistributionMetadataAdapterError(
                "Storage acknowledgement committed without a STORED Placement"
            )
        self._require_same_receipt(receipt)
        return persisted

    def mark_verified(
        self,
        placement: ShardPlacement,
        receipt: StorageReceipt,
    ) -> ShardPlacement:
        self._validate_pair(placement, receipt)
        current = self._require_current(placement.placement_id)

        if current.status is PlacementStatus.VERIFIED:
            self._require_same_receipt(receipt)
            return current
        if current.status is not PlacementStatus.STORED:
            raise PlacementStateError(
                f"Cannot verify Placement {current.placement_id!r} from "
                f"{current.status.value!r}"
            )

        batch = self._db.batch()
        self._placements.mark_verified(
            current.placement_id,
            receipt,
            current.updated_at,
            batch=batch,
        )
        batch.commit()
        persisted = self._require_current(current.placement_id)
        if persisted.status is not PlacementStatus.VERIFIED:
            raise DistributionMetadataAdapterError(
                "Verification receipt committed without a VERIFIED Placement"
            )
        self._require_same_receipt(receipt)
        return persisted

    def mark_failed(self, placement: ShardPlacement) -> ShardPlacement:
        if not isinstance(placement, ShardPlacement):
            raise TypeError("placement must be a ShardPlacement")
        current = self._require_current(placement.placement_id)
        if current.status is PlacementStatus.FAILED:
            return current
        if current.status not in (PlacementStatus.PENDING, PlacementStatus.STORED):
            raise PlacementStateError(
                f"Cannot mark Placement {current.placement_id!r} failed from "
                f"{current.status.value!r}"
            )

        batch = self._db.batch()
        self._placements.mark_failed(
            current.placement_id,
            current.updated_at,
            batch=batch,
        )
        batch.commit()
        return self._require_current(current.placement_id)

    def _require_current(self, placement_id: str) -> ShardPlacement:
        current = self._placements.get(placement_id)
        if current is None:
            raise PlacementStateError(f"Placement {placement_id!r} does not exist")
        return current

    @staticmethod
    def _validate_pair(
        placement: ShardPlacement,
        receipt: StorageReceipt,
    ) -> None:
        if not isinstance(placement, ShardPlacement):
            raise TypeError("placement must be a ShardPlacement")
        if not isinstance(receipt, StorageReceipt):
            raise TypeError("receipt must be a StorageReceipt")
        if (
            receipt.placement_id != placement.placement_id
            or receipt.generation_id != placement.generation_id
            or receipt.shard_index != placement.shard_index
            or receipt.storage_node_id != placement.storage_node_id
        ):
            raise PlacementConflictError(
                "Receipt identity does not match the supplied Placement"
            )

    def _require_same_receipt(self, receipt: StorageReceipt) -> None:
        persisted = self._receipts.get(receipt.receipt_id)
        if persisted != receipt:
            raise PlacementConflictError(
                f"Expected receipt {receipt.receipt_id!r} is not persisted identically"
            )


class MetadataGenerationDistributionLifecycle:
    """Implement ``GenerationDistributionLifecyclePort`` atomically."""

    def __init__(
        self,
        *,
        database: MetadataDB,
        lifecycle_service: GenerationLifecycleService,
    ) -> None:
        if database is None:
            raise TypeError("database is required")
        if lifecycle_service is None:
            raise TypeError("lifecycle_service is required")
        self._db = database
        self._lifecycle = lifecycle_service

    def start_storing(
        self,
        generation_id: str,
        expected_updated_at: int,
    ) -> Generation:
        if not isinstance(generation_id, str) or not generation_id.strip():
            raise ValueError("generation_id must be a non-empty string")
        if isinstance(expected_updated_at, bool) or not isinstance(
            expected_updated_at, int
        ):
            raise TypeError("expected_updated_at must be an integer timestamp")

        current = self._lifecycle.get(generation_id)
        if current is None:
            raise GenerationDistributionStateError(
                f"Generation {generation_id!r} does not exist"
            )
        if current.status is GenerationStatus.STORING:
            # Idempotent resume: the transition was committed by an earlier run.
            return current
        if current.status is not GenerationStatus.ENCODED:
            raise GenerationDistributionStateError(
                f"Generation {generation_id!r} cannot start distribution from "
                f"{current.status.value!r}"
            )
        if current.updated_at != expected_updated_at:
            raise GenerationDistributionStateError(
                "Generation changed since the caller read its lifecycle version"
            )

        batch = self._db.batch()
        updated = self._lifecycle.start_storing(
            generation_id,
            expected_updated_at,
            batch=batch,
        )
        batch.commit()
        persisted = self._lifecycle.get(generation_id)
        if persisted is None or persisted.status is not GenerationStatus.STORING:
            raise DistributionMetadataAdapterError(
                "Generation distribution transition did not persist STORING"
            )
        return persisted


class MetadataGenerationDistributionReader:
    """Implement ``DistributionGenerationReaderPort``"""

    def __init__(
        self,
        *,
        database: MetadataDB,
        lifecycle_service: GenerationLifecycleService,
        shard_service: GenerationShardService,
    ) -> None:
        if database is None:
            raise TypeError("database is required")
        if lifecycle_service is None:
            raise TypeError("lifecycle_service is required")
        if shard_service is None:
            raise TypeError("shard_service is required")
        self._db = database
        self._lifecycle = lifecycle_service
        self._shard = shard_service

    def get_generation(self, generation_id: str) -> Generation | None:
        return self._lifecycle.get(generation_id)

    def get_shard(self, generation_id: str, shard_index: int) -> GenerationShard | None:
        return self._shard.get_shard(generation_id, shard_index)

    def list_shards(self, generation_id: str) -> tuple[GenerationShard, ...]:
        return self._shard.list_shards(generation_id)
