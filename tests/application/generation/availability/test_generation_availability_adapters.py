from __future__ import annotations

from dataclasses import replace
from uuid import uuid4

import pytest

from engram.application.generation.availability import (
    GenerationAvailabilityAdapterError,
    MetadataGenerationAvailabilityLifecycle,
    MetadataGenerationAvailabilityReader,
)
from engram.metadata.physical import Generation, GenerationStatus, ShardAvailabilitySnapshot


class FakeBatch:
    def __init__(self):
        self.committed = False

    def commit(self):
        self.committed = True


class FakeDB:
    def __init__(self):
        self.batches = []

    def batch(self):
        batch = FakeBatch()
        self.batches.append(batch)
        return batch


class FakeLifecycleService:
    def __init__(self, generation):
        self.generation = generation
        self.calls = []

    def get(self, generation_id):
        if self.generation and self.generation.generation_id == generation_id:
            return self.generation
        return None

    def _mark(self, status, generation_id, expected_updated_at, snapshot, *, batch):
        self.calls.append((status, generation_id, expected_updated_at, snapshot, batch))
        self.generation = replace(
            self.generation,
            status=status,
            completed_at=max(self.generation.updated_at, 200),
            updated_at=max(self.generation.updated_at, 200),
        )
        return self.generation

    def mark_available(self, generation_id, expected_updated_at, snapshot, *, batch):
        return self._mark(GenerationStatus.AVAILABLE, generation_id, expected_updated_at, snapshot, batch=batch)

    def mark_degraded(self, generation_id, expected_updated_at, snapshot, *, batch):
        return self._mark(GenerationStatus.DEGRADED, generation_id, expected_updated_at, snapshot, batch=batch)

    def mark_lost(self, generation_id, expected_updated_at, snapshot, *, batch):
        return self._mark(GenerationStatus.LOST, generation_id, expected_updated_at, snapshot, batch=batch)


def make_generation(status=GenerationStatus.STORING, updated_at=100):
    return Generation(
        generation_id=str(uuid4()),
        data_shards=2,
        total_shards=3,
        status=status,
        created_at=1,
        updated_at=updated_at,
        sealed_at=10,
        encoded_at=20,
        completed_at=updated_at if status in {
            GenerationStatus.AVAILABLE,
            GenerationStatus.DEGRADED,
            GenerationStatus.LOST,
        } else None,
    )


def test_reader_delegates_to_domain_services():
    generation = make_generation()
    snapshot = ShardAvailabilitySnapshot(generation.generation_id, frozenset({0, 2}))

    class Lifecycle:
        def get(self, generation_id):
            return generation

    class Placements:
        def get_availability_snapshot(self, generation_id):
            return snapshot

    reader = MetadataGenerationAvailabilityReader(
        lifecycle_service=Lifecycle(), placement_service=Placements()
    )

    assert reader.get_generation(generation.generation_id) is generation
    assert reader.get_availability_snapshot(generation.generation_id) is snapshot


def test_lifecycle_adapter_commits_availability_transition_atomically():
    generation = make_generation()
    lifecycle = FakeLifecycleService(generation)
    db = FakeDB()
    adapter = MetadataGenerationAvailabilityLifecycle(
        database=db, lifecycle_service=lifecycle
    )
    snapshot = ShardAvailabilitySnapshot(generation.generation_id, frozenset({0, 1, 2}))

    updated = adapter.mark_available(generation.generation_id, 100, snapshot)

    assert updated.status is GenerationStatus.AVAILABLE
    assert len(db.batches) == 1 and db.batches[0].committed
    assert lifecycle.calls[0][0] is GenerationStatus.AVAILABLE
    assert lifecycle.calls[0][3] is snapshot


def test_lifecycle_adapter_is_idempotent_when_transition_already_committed():
    generation = make_generation(GenerationStatus.AVAILABLE, updated_at=200)
    lifecycle = FakeLifecycleService(generation)
    db = FakeDB()
    adapter = MetadataGenerationAvailabilityLifecycle(
        database=db, lifecycle_service=lifecycle
    )
    snapshot = ShardAvailabilitySnapshot(generation.generation_id, frozenset({0, 1, 2}))

    updated = adapter.mark_available(generation.generation_id, 100, snapshot)

    assert updated is generation
    assert db.batches == []
    assert lifecycle.calls == []


def test_lifecycle_adapter_rejects_stale_generation_timestamp():
    generation = make_generation()
    adapter = MetadataGenerationAvailabilityLifecycle(
        database=FakeDB(), lifecycle_service=FakeLifecycleService(generation)
    )
    snapshot = ShardAvailabilitySnapshot(generation.generation_id, frozenset({0, 1, 2}))

    with pytest.raises(GenerationAvailabilityAdapterError, match="changed"):
        adapter.mark_available(generation.generation_id, 99, snapshot)


def test_lifecycle_adapter_rejects_snapshot_for_another_generation():
    generation = make_generation()
    adapter = MetadataGenerationAvailabilityLifecycle(
        database=FakeDB(), lifecycle_service=FakeLifecycleService(generation)
    )
    snapshot = ShardAvailabilitySnapshot(str(uuid4()), frozenset({0, 1, 2}))

    with pytest.raises(ValueError, match="another Generation"):
        adapter.mark_available(generation.generation_id, 100, snapshot)
