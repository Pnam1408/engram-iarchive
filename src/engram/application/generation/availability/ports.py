"""Ports consumed by GenerationAvailabilityService."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from engram.metadata.physical import (
    Generation,
    GenerationStatus,
    ShardAvailabilitySnapshot,
)


@runtime_checkable
class GenerationAvailabilityReaderPort(Protocol):
    """Read Generation state and receipt-validated shard availability."""

    def get_generation(self, generation_id: str) -> Generation | None:
        ...

    def get_availability_snapshot(
        self, generation_id: str
    ) -> ShardAvailabilitySnapshot:
        ...


@runtime_checkable
class GenerationAvailabilityLifecyclePort(Protocol):
    """Persist the availability classification through lifecycle transitions."""

    def mark_available(
        self,
        generation_id: str,
        expected_updated_at: int,
        snapshot: ShardAvailabilitySnapshot,
    ) -> Generation:
        ...

    def mark_degraded(
        self,
        generation_id: str,
        expected_updated_at: int,
        snapshot: ShardAvailabilitySnapshot,
    ) -> Generation:
        ...

    def mark_lost(
        self,
        generation_id: str,
        expected_updated_at: int,
        snapshot: ShardAvailabilitySnapshot,
    ) -> Generation:
        ...
