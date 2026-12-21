from __future__ import annotations

from dataclasses import replace
from uuid import uuid4

import pytest

from engram.application.generation.availability import (
    GenerationAvailabilityIntegrityError,
    GenerationAvailabilityNotFoundError,
    GenerationAvailabilityService,
    GenerationAvailabilityStateError,
)
from engram.metadata.physical import (
    Generation,
    GenerationStatus,
    ShardAvailabilitySnapshot,
)


class FakeReader:
    def __init__(self, generation=None, snapshot=None):
        self.generation = generation
        self.snapshot = snapshot

    def get_generation(self, generation_id):
        return self.generation

    def get_availability_snapshot(self, generation_id):
        return self.snapshot


class FakeLifecycle:
    def __init__(self, generation):
        self.generation = generation
        self.calls = []

    def _apply(self, status, generation_id, expected_updated_at, snapshot):
        self.calls.append((status, generation_id, expected_updated_at, snapshot))
        self.generation = replace(
            self.generation,
            status=status,
            completed_at=max(self.generation.updated_at, 200),
            updated_at=max(self.generation.updated_at, 200),
        )
        return self.generation

    def mark_available(self, generation_id, expected_updated_at, snapshot):
        return self._apply(
            GenerationStatus.AVAILABLE, generation_id, expected_updated_at, snapshot
        )

    def mark_degraded(self, generation_id, expected_updated_at, snapshot):
        return self._apply(
            GenerationStatus.DEGRADED, generation_id, expected_updated_at, snapshot
        )

    def mark_lost(self, generation_id, expected_updated_at, snapshot):
        return self._apply(
            GenerationStatus.LOST, generation_id, expected_updated_at, snapshot
        )


def make_generation(status=GenerationStatus.STORING):
    return Generation(
        generation_id=str(uuid4()),
        data_shards=2,
        total_shards=3,
        status=status,
        created_at=1,
        updated_at=100,
        sealed_at=10,
        encoded_at=20,
        completed_at=(
            100
            if status
            in {
                GenerationStatus.AVAILABLE,
                GenerationStatus.DEGRADED,
                GenerationStatus.LOST,
            }
            else None
        ),
    )


def build_service(generation, indices):
    snapshot = ShardAvailabilitySnapshot(generation.generation_id, frozenset(indices))
    reader = FakeReader(generation, snapshot)
    lifecycle = FakeLifecycle(generation)
    return (
        GenerationAvailabilityService(reader=reader, lifecycle=lifecycle),
        reader,
        lifecycle,
    )


def test_evaluate_marks_available_when_every_shard_index_is_verified():
    generation = make_generation()
    service, _, lifecycle = build_service(generation, {0, 1, 2})

    result = service.evaluate(generation.generation_id)

    assert result.status is GenerationStatus.AVAILABLE
    assert result.verified_count == 3
    assert lifecycle.calls[0][0] is GenerationStatus.AVAILABLE


def test_evaluate_marks_degraded_when_at_least_k_but_not_all_indices_are_verified():
    generation = make_generation()
    service, _, lifecycle = build_service(generation, {0, 2})

    result = service.evaluate(generation.generation_id)

    assert result.status is GenerationStatus.DEGRADED
    assert result.verified_shard_indices == (0, 2)
    assert lifecycle.calls[0][0] is GenerationStatus.DEGRADED


def test_evaluate_marks_lost_when_fewer_than_k_indices_are_verified():
    generation = make_generation()
    service, _, lifecycle = build_service(generation, {1})

    result = service.evaluate(generation.generation_id)

    assert result.status is GenerationStatus.LOST
    assert result.verified_count == 1
    assert lifecycle.calls[0][0] is GenerationStatus.LOST


def test_duplicate_placements_do_not_increase_verified_index_count():
    generation = make_generation()
    service, _, _ = build_service(generation, {0, 1})

    result = service.evaluate(generation.generation_id)

    assert result.verified_count == 2
    assert result.status is GenerationStatus.DEGRADED


def test_evaluate_is_idempotent_when_status_already_matches_snapshot():
    generation = make_generation(GenerationStatus.AVAILABLE)
    service, _, lifecycle = build_service(generation, {0, 1, 2})

    result = service.evaluate(generation.generation_id)

    assert result.status is GenerationStatus.AVAILABLE
    assert lifecycle.calls == []


def test_available_generation_can_become_degraded_after_placement_loss():
    generation = make_generation(GenerationStatus.AVAILABLE)
    service, _, lifecycle = build_service(generation, {0, 1})

    result = service.evaluate(generation.generation_id)

    assert result.status is GenerationStatus.DEGRADED
    assert lifecycle.calls[0][0] is GenerationStatus.DEGRADED


def test_degraded_generation_can_become_available_again():
    generation = make_generation(GenerationStatus.DEGRADED)
    service, _, lifecycle = build_service(generation, {0, 1, 2})

    result = service.evaluate(generation.generation_id)

    assert result.status is GenerationStatus.AVAILABLE
    assert lifecycle.calls[0][0] is GenerationStatus.AVAILABLE


def test_lost_generation_is_terminal_even_if_snapshot_later_improves():
    generation = make_generation(GenerationStatus.LOST)
    service, _, lifecycle = build_service(generation, {0, 1, 2})

    with pytest.raises(GenerationAvailabilityStateError, match="LOST is terminal"):
        service.evaluate(generation.generation_id)
    assert lifecycle.calls == []


def test_evaluate_rejects_generation_before_storing():
    generation = make_generation(GenerationStatus.ENCODED)
    service, _, _ = build_service(generation, {0, 1, 2})

    with pytest.raises(GenerationAvailabilityStateError):
        service.evaluate(generation.generation_id)


def test_evaluate_rejects_snapshot_for_another_generation():
    generation = make_generation()
    service, reader, _ = build_service(generation, {0, 1, 2})
    reader.snapshot = ShardAvailabilitySnapshot(str(uuid4()), frozenset({0, 1, 2}))

    with pytest.raises(GenerationAvailabilityIntegrityError):
        service.evaluate(generation.generation_id)


def test_evaluate_rejects_out_of_range_shard_index():
    generation = make_generation()
    service, reader, _ = build_service(generation, {0, 1})
    reader.snapshot = ShardAvailabilitySnapshot(
        generation.generation_id, frozenset({0, 3})
    )

    with pytest.raises(GenerationAvailabilityIntegrityError):
        service.evaluate(generation.generation_id)
