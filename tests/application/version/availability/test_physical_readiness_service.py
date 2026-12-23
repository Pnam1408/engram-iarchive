from types import SimpleNamespace

import pytest

from engram.application.version.availability import (
    VersionAvailabilitySource,
    VersionPhysicalReadinessService,
)
from engram.metadata.physical import GenerationStatus
from engram.metadata.physical.services import ShardAvailabilitySnapshot


class Resolver:
    def __init__(self, refs):
        self.refs = refs

    def resolve_committed(self, object_id, sequence):
        return SimpleNamespace(
            object_id=object_id, version_id="version-1", sequence=sequence,
            refs=self.refs,
        )

    def resolve_pending(self, object_id, sequence):
        return self.resolve_committed(object_id, sequence)


class Placements:
    def __init__(self, mapping):
        self.mapping = mapping
        self.validated = []

    def list_for_chunk(self, object_id, chunk_id):
        return self.mapping.get(chunk_id, ())

    def validate(self, placement_id):
        self.validated.append(placement_id)
        return True


class Generations:
    def __init__(self, mapping):
        self.mapping = mapping

    def get(self, generation_id):
        return self.mapping.get(generation_id)


class Shards:
    def __init__(self, snapshots):
        self.snapshots = snapshots
        self.calls = []

    def get_availability_snapshot(self, generation_id):
        self.calls.append(generation_id)
        return self.snapshots[generation_id]


def make_service(refs, placements, generations, snapshots):
    return VersionPhysicalReadinessService(
        chunk_ref_resolver=Resolver(refs),
        chunk_placement_service=Placements(placements),
        generation_repository=Generations(generations),
        shard_placement_service=Shards(snapshots),
    )


def gen(generation_id, status=GenerationStatus.AVAILABLE, k=2, n=3):
    return SimpleNamespace(
        generation_id=generation_id, status=status,
        data_shards=k, total_shards=n,
    )


def ref(ref_id, chunk_id):
    return SimpleNamespace(chunk_ref_id=ref_id, chunk_id=chunk_id)


def placement(placement_id, generation_id):
    return SimpleNamespace(placement_id=placement_id, generation_id=generation_id)


def snapshot(generation_id, *indices):
    return ShardAvailabilitySnapshot(generation_id, frozenset(indices))


def test_version_ready_when_every_chunk_has_one_recoverable_generation():
    service = make_service(
        (ref("r1", "c1"), ref("r2", "c2")),
        {"c1": (placement("p1", "g1"),), "c2": (placement("p2", "g2"),)},
        {"g1": gen("g1"), "g2": gen("g2")},
        {"g1": snapshot("g1", 0, 2), "g2": snapshot("g2", 0, 1)},
    )
    result = service.evaluate_committed("object-1", 1)
    assert result.is_ready is True
    assert result.total_chunk_refs == result.available_chunk_refs == 2
    assert result.source is VersionAvailabilitySource.COMMITTED


def test_version_not_ready_if_one_chunk_has_no_placement():
    service = make_service(
        (ref("r1", "c1"), ref("r2", "c2")),
        {"c1": (placement("p1", "g1"),)},
        {"g1": gen("g1")},
        {"g1": snapshot("g1", 0, 1)},
    )
    result = service.evaluate_committed("object-1", 1)
    assert result.is_ready is False
    assert result.unavailable_chunk_refs == 1
    assert result.chunk_refs[1].reason == "no_chunk_placement"


def test_one_recoverable_generation_is_enough_among_multiple_sources():
    service = make_service(
        (ref("r1", "c1"),),
        {"c1": (placement("p1", "g1"), placement("p2", "g2"))},
        {"g1": gen("g1"), "g2": gen("g2")},
        {"g1": snapshot("g1", 0), "g2": snapshot("g2", 0, 1)},
    )
    result = service.evaluate_committed("object-1", 1)
    assert result.is_ready is True
    assert result.chunk_refs[0].recoverable_generation_ids == ("g2",)


def test_generation_availability_is_cached_per_evaluation():
    service = make_service(
        (ref("r1", "c1"), ref("r2", "c2")),
        {"c1": (placement("p1", "g1"),), "c2": (placement("p2", "g1"),)},
        {"g1": gen("g1")},
        {"g1": snapshot("g1", 0, 1)},
    )
    result = service.evaluate_committed("object-1", 1)
    assert result.is_ready is True
    assert service._shard_placements.calls == ["g1"]


def test_pre_distribution_generation_is_not_recoverable():
    service = make_service(
        (ref("r1", "c1"),),
        {"c1": (placement("p1", "g1"),)},
        {"g1": gen("g1", status=GenerationStatus.ENCODED)},
        {},
    )
    result = service.evaluate_committed("object-1", 1)
    assert result.is_ready is False
    assert result.chunk_refs[0].generations[0].verified_shard_count == 0


def test_empty_version_is_ready():
    service = make_service((), {}, {}, {})
    result = service.evaluate_committed("object-1", 1)
    assert result.is_ready is True
    assert result.total_chunk_refs == 0
