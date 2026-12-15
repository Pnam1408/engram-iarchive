from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from engram.application.verification.chunk_availability_checker import (
    ChunkAvailabilityChecker,
)
from engram.metadata.logical.models import ChunkRef, VersionDelta
from engram.metadata.logical.services.order_key import OrderKeyService
from engram.metadata.physical.models import GenerationStatus
from engram.metadata.physical.services import (
    ChunkPlacementIntegrityError,
)


def make_chunk_ref(
    *,
    chunk_id: str | None = None,
    order_key: str | None = None,
) -> ChunkRef:
    return ChunkRef(
        chunk_ref_id=str(uuid4()),
        chunk_id=chunk_id or str(uuid4()),
        order_key=order_key or OrderKeyService().generate_between(None, None),
    )


def make_delta(
    *chunk_refs: ChunkRef,
) -> VersionDelta:
    return VersionDelta(
        object_id="object-A",
        version_id=str(uuid4()),
        sequence=1,
        added_chunks=tuple(chunk_refs),
        removed_chunk_ref_ids=(),
        created_at=1_000_000_000,
    )


def make_placement(
    *,
    generation_id: str | None = None,
):
    return SimpleNamespace(
        placement_id=str(uuid4()),
        generation_id=generation_id or str(uuid4()),
    )


def make_generation(status: GenerationStatus):
    return SimpleNamespace(status=status)


@pytest.fixture
def placement_service():
    return Mock()


@pytest.fixture
def generation_repository():
    return Mock()


@pytest.fixture
def pending_chunk_source_resolver():
    return Mock()


@pytest.fixture
def checker(placement_service, generation_repository, pending_chunk_source_resolver):
    return ChunkAvailabilityChecker(
        chunk_placement_service=placement_service,
        generation_repository=generation_repository,
        pending_chunk_source_resolver=pending_chunk_source_resolver,
    )


def test_all_chunks_in_submission_are_available(
    checker,
    placement_service,
    generation_repository,
    pending_chunk_source_resolver,
):
    chunk = make_chunk_ref()
    delta = make_delta(chunk)

    result = checker.check(
        delta,
        frozenset({chunk.chunk_id}),
    )

    assert result is True
    placement_service.list_for_chunk.assert_not_called()
    generation_repository.get.assert_not_called()
    pending_chunk_source_resolver.is_available.assert_not_called()


def test_available_generation_satisfies_chunk_reference(
    checker,
    placement_service,
    generation_repository,
    pending_chunk_source_resolver,
):
    chunk = make_chunk_ref()
    delta = make_delta(chunk)

    placement = make_placement()
    placement_service.list_for_chunk.return_value = (placement,)
    generation_repository.get.return_value = make_generation(GenerationStatus.AVAILABLE)

    result = checker.check(delta, frozenset())

    assert result is True

    placement_service.list_for_chunk.assert_called_once_with(
        delta.object_id,
        chunk.chunk_id,
    )
    placement_service.validate.assert_called_once_with(placement.placement_id)
    generation_repository.get.assert_called_once_with(placement.generation_id)
    pending_chunk_source_resolver.is_available.assert_not_called()


def test_degraded_generation_satisfies_chunk_reference(
    checker,
    placement_service,
    generation_repository,
    pending_chunk_source_resolver,
):
    chunk = make_chunk_ref()
    delta = make_delta(chunk)

    placement = make_placement()
    placement_service.list_for_chunk.return_value = (placement,)
    generation_repository.get.return_value = make_generation(GenerationStatus.DEGRADED)

    assert checker.check(delta, frozenset()) is True
    pending_chunk_source_resolver.is_available.assert_not_called()


def test_lost_generation_does_not_satisfy_chunk_reference(
    checker, placement_service, generation_repository, pending_chunk_source_resolver
):
    chunk = make_chunk_ref()
    delta = make_delta(chunk)

    placement = make_placement()
    placement_service.list_for_chunk.return_value = (placement,)
    generation_repository.get.return_value = make_generation(GenerationStatus.LOST)
    pending_chunk_source_resolver.is_available.return_value = False

    assert checker.check(delta, frozenset()) is False


def test_missing_placement_does_not_satisfy_chunk_reference(
    checker,
    placement_service,
    pending_chunk_source_resolver,
):
    chunk = make_chunk_ref()
    delta = make_delta(chunk)

    placement_service.list_for_chunk.return_value = ()
    pending_chunk_source_resolver.is_available.return_value = False

    assert checker.check(delta, frozenset()) is False


def test_one_available_generation_is_enough_when_multiple_placements_exist(
    checker, placement_service, generation_repository, pending_chunk_source_resolver
):
    chunk = make_chunk_ref()
    delta = make_delta(chunk)

    lost_placement = make_placement()
    available_placement = make_placement()

    placement_service.list_for_chunk.return_value = (
        lost_placement,
        available_placement,
    )

    generation_repository.get.side_effect = [
        make_generation(GenerationStatus.LOST),
        make_generation(GenerationStatus.AVAILABLE),
    ]

    assert checker.check(delta, frozenset()) is True

    assert placement_service.validate.call_count == 2
    assert generation_repository.get.call_count == 2

    pending_chunk_source_resolver.is_available.assert_not_called()


def test_all_chunk_refs_must_be_available(
    checker, placement_service, generation_repository, pending_chunk_source_resolver
):
    first = make_chunk_ref()
    second = make_chunk_ref(
        order_key=OrderKeyService().generate_between(first.order_key, None)
    )
    delta = make_delta(first, second)

    first_placement = make_placement()

    def find_placements(object_id, chunk_id):
        if chunk_id == first.chunk_id:
            return (first_placement,)
        return ()

    placement_service.list_for_chunk.side_effect = find_placements
    generation_repository.get.return_value = make_generation(GenerationStatus.AVAILABLE)
    pending_chunk_source_resolver.is_available.return_value = False

    assert checker.check(delta, frozenset()) is False


def test_submission_chunk_must_be_referenced_by_delta(checker):
    chunk = make_chunk_ref()
    delta = make_delta(chunk)

    unrelated_chunk_id = str(uuid4())

    assert (
        checker.check(
            delta,
            frozenset({unrelated_chunk_id}),
        )
        is False
    )


def test_placement_integrity_error_is_propagated(
    checker,
    placement_service,
):
    chunk = make_chunk_ref()
    delta = make_delta(chunk)

    placement = make_placement()
    placement_service.list_for_chunk.return_value = (placement,)
    placement_service.validate.side_effect = ChunkPlacementIntegrityError(
        "Invalid ChunkPlacement metadata"
    )

    with pytest.raises(ChunkPlacementIntegrityError):
        checker.check(delta, frozenset())
