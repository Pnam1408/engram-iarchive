"""Metadata adapters for Generation availability ports."""

from __future__ import annotations

from engram.metadata.database import MetadataDB
from engram.metadata.physical import (
    Generation,
    GenerationStatus,
    ShardAvailabilitySnapshot,
)
from engram.metadata.physical.services.generation_lifecycle import (
    GenerationLifecycleService,
)
from engram.metadata.physical.services.shard_placement import ShardPlacementService


class GenerationAvailabilityAdapterError(RuntimeError):
    """Base error for Generation availability metadata adapters."""


class MetadataGenerationAvailabilityReader:
    """Combine lifecycle and placement domain services into the reader port.

    ``ShardPlacementService.get_availability_snapshot`` validates the persisted
    ACK and verification receipts before counting any VERIFIED placement.
    """

    def __init__(
        self,
        *,
        lifecycle_service: GenerationLifecycleService,
        placement_service: ShardPlacementService,
    ) -> None:
        if lifecycle_service is None:
            raise TypeError("lifecycle_service is required")
        if placement_service is None:
            raise TypeError("placement_service is required")
        self._lifecycle = lifecycle_service
        self._placements = placement_service

    def get_generation(self, generation_id: str) -> Generation | None:
        return self._lifecycle.get(generation_id)

    def get_availability_snapshot(
        self, generation_id: str
    ) -> ShardAvailabilitySnapshot:
        return self._placements.get_availability_snapshot(generation_id)


class MetadataGenerationAvailabilityLifecycle:
    """Persist availability transitions atomically using a MetadataBatch."""

    _METHODS = {
        GenerationStatus.AVAILABLE: "mark_available",
        GenerationStatus.DEGRADED: "mark_degraded",
        GenerationStatus.LOST: "mark_lost",
    }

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

    def mark_available(self, generation_id, expected_updated_at, snapshot):
        return self._transition(
            GenerationStatus.AVAILABLE, generation_id, expected_updated_at, snapshot
        )

    def mark_degraded(self, generation_id, expected_updated_at, snapshot):
        return self._transition(
            GenerationStatus.DEGRADED, generation_id, expected_updated_at, snapshot
        )

    def mark_lost(self, generation_id, expected_updated_at, snapshot):
        return self._transition(
            GenerationStatus.LOST, generation_id, expected_updated_at, snapshot
        )

    def _transition(self, target, generation_id, expected_updated_at, snapshot):
        if not isinstance(generation_id, str) or not generation_id.strip():
            raise ValueError("generation_id must be a non-empty string")
        if isinstance(expected_updated_at, bool) or not isinstance(
            expected_updated_at, int
        ):
            raise TypeError("expected_updated_at must be an integer timestamp")
        if not isinstance(snapshot, ShardAvailabilitySnapshot):
            raise TypeError("snapshot must be a ShardAvailabilitySnapshot")
        if snapshot.generation_id != generation_id:
            raise ValueError("snapshot belongs to another Generation")

        current = self._lifecycle.get(generation_id)
        if current is None:
            raise GenerationAvailabilityAdapterError(
                f"Generation {generation_id!r} does not exist"
            )
        indices = snapshot.verified_shard_indices
        if any(index >= current.total_shards for index in indices):
            raise ValueError("snapshot contains an out-of-range shard index")
        count = len(indices)
        classified = (
            GenerationStatus.AVAILABLE
            if count == current.total_shards
            else GenerationStatus.DEGRADED
            if count >= current.data_shards
            else GenerationStatus.LOST
        )
        if classified is not target:
            raise ValueError(
                f"snapshot classifies as {classified.value!r}, not {target.value!r}"
            )
        if current.status is target:
            # Safe retry after a previous invocation committed successfully.
            return current
        if current.updated_at != expected_updated_at:
            raise GenerationAvailabilityAdapterError(
                "Generation changed since the caller read its lifecycle version"
            )

        method = getattr(self._lifecycle, self._METHODS[target])
        batch = self._db.batch()
        method(
            generation_id,
            expected_updated_at,
            snapshot,
            batch=batch,
        )
        batch.commit()

        persisted = self._lifecycle.get(generation_id)
        if persisted is None or persisted.status is not target:
            raise GenerationAvailabilityAdapterError(
                f"Generation availability transition to {target.value!r} "
                "did not persist"
            )
        return persisted
