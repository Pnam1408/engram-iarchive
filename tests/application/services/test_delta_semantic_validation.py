from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest

from engram.application.services.pending_version_admission import (
    PendingChainCorruptionError,
    VersionAdmissionCoordinator,
    InvalidVersionCandidateError,
)
from engram.application.resolution import VersionChunkRefResolutionError
from engram.metadata.logical.models import ChunkRef, VersionDelta
from engram.metadata.logical.services.delta_applier import DeltaApplier


class FakeResolver:
    def __init__(self, refs=(), error=None):
        self.refs = refs
        self.error = error
        self.calls = []

    def resolve_committed(self, object_id, sequence):
        self.calls.append(("committed", object_id, sequence))
        if self.error:
            raise self.error
        return SimpleNamespace(refs=self.refs)

    def resolve_pending(self, object_id, sequence):
        self.calls.append(("pending", object_id, sequence))
        if self.error:
            raise self.error
        return SimpleNamespace(refs=self.refs)


def make_delta(*, sequence=2, added=(), removed=()):
    return VersionDelta(
        object_id=str(uuid4()),
        version_id=str(uuid4()),
        sequence=sequence,
        added_chunks=tuple(added),
        removed_chunk_ref_ids=tuple(removed),
        created_at=100,
    )


def make_ref(*, order_key="a1"):
    return ChunkRef(
        chunk_ref_id=str(uuid4()),
        chunk_id=str(uuid4()),
        order_key=order_key,
    )


def make_coordinator(resolver):
    coordinator = VersionAdmissionCoordinator.__new__(VersionAdmissionCoordinator)
    coordinator._chunk_ref_resolver = resolver
    coordinator._delta_applier = DeltaApplier()
    return coordinator


def test_valid_delta_is_applied_against_committed_head():
    existing = make_ref(order_key="a0")
    added = make_ref(order_key="a1")
    resolver = FakeResolver((existing,))
    coordinator = make_coordinator(resolver)
    obj = SimpleNamespace(object_id="object-1", head_sequence=4)
    delta = make_delta(sequence=5, added=(added,))

    coordinator._validate_delta_semantics(
        obj=obj,
        pending_head=None,
        delta=delta,
    )

    assert resolver.calls == [("committed", "object-1", 4)]


def test_valid_delta_uses_resolved_pending_head_state():
    existing = make_ref(order_key="a0")
    added = make_ref(order_key="a1")
    resolver = FakeResolver((existing,))
    coordinator = make_coordinator(resolver)
    obj = SimpleNamespace(object_id="object-1", head_sequence=4)
    pending_head = SimpleNamespace(sequence=6)
    delta = make_delta(sequence=7, added=(added,))

    coordinator._validate_delta_semantics(
        obj=obj,
        pending_head=pending_head,
        delta=delta,
    )

    assert resolver.calls == [("pending", "object-1", 6)]


def test_first_version_uses_empty_state_without_resolver_call():
    resolver = FakeResolver()
    coordinator = make_coordinator(resolver)
    obj = SimpleNamespace(object_id="object-1", head_sequence=0)
    delta = make_delta(sequence=1, added=(make_ref(),))

    coordinator._validate_delta_semantics(
        obj=obj,
        pending_head=None,
        delta=delta,
    )

    assert resolver.calls == []


def test_delta_removing_unknown_chunk_ref_is_rejected():
    resolver = FakeResolver(())
    coordinator = make_coordinator(resolver)
    obj = SimpleNamespace(object_id="object-1", head_sequence=1)
    delta = make_delta(sequence=2, removed=(str(uuid4()),))

    with pytest.raises(InvalidVersionCandidateError, match="not applicable"):
        coordinator._validate_delta_semantics(
            obj=obj,
            pending_head=None,
            delta=delta,
        )


def test_delta_reusing_existing_order_key_is_rejected():
    existing = make_ref(order_key="a0")
    added = make_ref(order_key="a0")
    resolver = FakeResolver((existing,))
    coordinator = make_coordinator(resolver)
    obj = SimpleNamespace(object_id="object-1", head_sequence=1)
    delta = make_delta(sequence=2, added=(added,))

    with pytest.raises(InvalidVersionCandidateError, match="not applicable"):
        coordinator._validate_delta_semantics(
            obj=obj,
            pending_head=None,
            delta=delta,
        )


def test_parent_state_resolution_failure_is_treated_as_pending_chain_corruption():
    resolver = FakeResolver(error=VersionChunkRefResolutionError("broken history"))
    coordinator = make_coordinator(resolver)
    obj = SimpleNamespace(object_id="object-1", head_sequence=3)
    delta = make_delta(sequence=4)

    with pytest.raises(PendingChainCorruptionError, match="Unable to resolve"):
        coordinator._validate_delta_semantics(
            obj=obj,
            pending_head=None,
            delta=delta,
        )
