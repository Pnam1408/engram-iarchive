from uuid import UUID

import pytest

from engram.client.models import (
    ChunkResolutionResult,
    ClientObjectState,
    ClientPendingVersion,
    ResolvedChunkOccurrence,
    UpdateRequest,
    UpdateStrategyType,
)
from engram.client.services import ClientLogicalUpdatePlanner, LogicalHeadMismatchError
from engram.metadata.logical.services import (
    Ed25519VersionSigner,
    SequenceDiffPlanner,
    VersionBuilder,
)


def uid(value: int) -> str:
    return str(UUID(int=value, version=4))


class FakeResolver:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def resolve(self, request):
        self.calls.append(request)
        return self.result


def make_planner(result, *, ref_ids=(), version_id=uid(900)):
    ref_iter = iter(ref_ids)
    resolver = FakeResolver(result)
    return (
        ClientLogicalUpdatePlanner(
            resolver,
            SequenceDiffPlanner(id_factory=lambda: next(ref_iter)),
            VersionBuilder(),
            version_id_factory=lambda: version_id,
            clock_ms=lambda: 500,
        ),
        resolver,
    )


def test_first_sparse_update_builds_signed_version_and_complete_plan():
    result = ChunkResolutionResult(
        occurrences=(
            ResolvedChunkOccurrence(uid(10), 0, 0, 4),
            ResolvedChunkOccurrence(uid(11), 1, 4, 4),
        ),
        new_chunks=(),
    )
    planner, resolver = make_planner(result, ref_ids=(uid(20), uid(21)))
    signer = Ed25519VersionSigner.generate()

    plan = planner.plan(
        UpdateRequest("object-1", b"abcdefgh", UpdateStrategyType.SPARSE_UPDATE, 0),
        None,
        signer=signer,
    )

    assert resolver.calls[0].data == b"abcdefgh"
    assert plan.version.sequence == 1
    assert plan.version.parent_version_id is None
    assert plan.delta.sequence == 1
    assert tuple(ref.chunk_id for ref in plan.resulting_chunk_refs) == (
        uid(10),
        uid(11),
    )
    assert len(plan.delta.added_chunks) == 2
    assert plan.delta.removed_chunk_ref_ids == ()
    assert plan.strategy is UpdateStrategyType.SPARSE_UPDATE


def test_append_uses_pending_logical_head_and_preserves_existing_chunk_refs():
    first_result = ChunkResolutionResult(
        occurrences=(ResolvedChunkOccurrence(uid(10), 0, 0, 4),),
        new_chunks=(),
    )
    first_planner, _ = make_planner(first_result, ref_ids=(uid(20),))
    signer = Ed25519VersionSigner.generate()
    first = first_planner.plan(
        UpdateRequest("object-1", b"aaaa", UpdateStrategyType.SPARSE_UPDATE, 0),
        None,
        signer=signer,
    )
    state = ClientObjectState(
        object_id="object-1",
        committed_head_version=None,
        committed_chunk_refs=(),
        pending_versions=(
            ClientPendingVersion(
                version=first.version,
                resulting_chunk_refs=first.resulting_chunk_refs,
                accepted_at=501,
            ),
        ),
    )

    append_result = ChunkResolutionResult(
        occurrences=(ResolvedChunkOccurrence(uid(11), 0, 0, 4),),
        new_chunks=(),
    )
    planner, resolver = make_planner(
        append_result, ref_ids=(uid(22),), version_id=uid(901)
    )
    plan = planner.plan(
        UpdateRequest("object-1", b"bbbb", UpdateStrategyType.APPEND, 1),
        state,
        signer=signer,
    )

    assert resolver.calls[0].data == b"bbbb"
    assert plan.version.sequence == 2
    assert plan.version.parent_version_id == first.version.version_id
    assert plan.previous_chunk_refs == first.resulting_chunk_refs
    assert tuple(ref.chunk_id for ref in plan.resulting_chunk_refs) == (
        uid(10),
        uid(11),
    )
    assert len(plan.delta.added_chunks) == 1
    assert plan.delta.removed_chunk_ref_ids == ()


def test_stale_expected_head_is_rejected_before_chunk_resolution():
    result = ChunkResolutionResult(occurrences=(), new_chunks=())
    planner, resolver = make_planner(result)

    with pytest.raises(LogicalHeadMismatchError):
        planner.plan(
            UpdateRequest("object-1", b"x", UpdateStrategyType.APPEND, 1),
            None,
            signer=Ed25519VersionSigner.generate(),
        )

    assert resolver.calls == []
