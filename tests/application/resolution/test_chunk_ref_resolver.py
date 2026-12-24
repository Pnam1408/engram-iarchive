from dataclasses import replace
from uuid import uuid4

import pytest

from engram.application.models import (
    PendingVersion,
    PendingCommitStatus,
)
from engram.contract import StorageSubmission
from engram.application.models.object_pending_head import ObjectPendingHead
from engram.application.resolution.version_chunk_ref_resolver import (
    ChunkRefResolutionSource,
    VersionChunkRefHistoryError,
    VersionChunkRefResolver,
)
from engram.commitment.version import VersionCommitmentService
from engram.metadata.logical.models import ChunkRef, Object, Version, VersionDelta
from engram.metadata.logical.services.object_chunk_index_rebuilder import (
    ObjectChunkIndexRebuildResult,
)

OBJECT_ID = "object-A"


class FakeObjects:
    def __init__(self, value):
        self.value = value

    def get(self, object_id):
        return self.value if self.value and self.value.object_id == object_id else None


class FakeVersions:
    def __init__(self, values=()):
        self.values = {(v.object_id, v.sequence): v for v in values}

    def get(self, object_id, sequence):
        return self.values.get((object_id, sequence))


class FakeIndex:
    def __init__(self, sequence=0, refs=()):
        self.sequence = sequence
        self.refs = tuple(refs)

    def get_sequence(self, object_id):
        return self.sequence

    def list_for_object(self, object_id):
        return self.refs


class FakeChunks:
    def __init__(self, chunk_ids=()):
        self.chunk_ids = set(chunk_ids)

    def get(self, object_id, chunk_id):
        return object() if chunk_id in self.chunk_ids else None


class FakeRebuilder:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def reconstruct(self, object_id, sequence):
        self.calls.append((object_id, sequence))
        return self.result


class FakePendingVersions:
    def __init__(self, values=()):
        self.values = {(p.version.object_id, p.version.sequence): p for p in values}

    def get(self, object_id, sequence):
        return self.values.get((object_id, sequence))

    def list_for_object(self, object_id, *, start_sequence=1, limit=None):
        values = [
            self.values[(object_id, seq)]
            for seq in sorted(
                seq
                for (oid, seq) in self.values
                if oid == object_id and seq >= start_sequence
            )
        ]
        return tuple(values if limit is None else values[:limit])


class FakePendingHeads:
    def __init__(self, value):
        self.value = value

    def get(self, object_id):
        return self.value if self.value and self.value.object_id == object_id else None


def make_ref(chunk_id=None, ref_id=None, order_key="a0"):
    return ChunkRef(
        chunk_ref_id=ref_id or str(uuid4()),
        chunk_id=chunk_id or str(uuid4()),
        order_key=order_key,
    )


def make_delta(sequence, refs=(), removed=(), version_id=None, created_at=None):
    return VersionDelta(
        object_id=OBJECT_ID,
        version_id=version_id or str(uuid4()),
        sequence=sequence,
        added_chunks=tuple(refs),
        removed_chunk_ref_ids=tuple(removed),
        created_at=created_at if created_at is not None else sequence * 100,
    )


def make_version(delta, parent=None, commitments=None):
    commitments = commitments or VersionCommitmentService()
    return Version(
        version_id=delta.version_id,
        object_id=OBJECT_ID,
        sequence=delta.sequence,
        parent_version_id=parent.version_id if parent else None,
        delta_root=commitments.compute_delta_root(delta),
        previous_version_hash=(
            commitments.compute_manifest_hash(parent) if parent else None
        ),
        codec="test",
        writer_public_key=b"p" * 32,
        signature=b"s" * 64,
        created_at=delta.created_at,
    )


def make_pending(version, delta):
    return PendingVersion(
        version=version,
        delta=delta,
        storage_submission=StorageSubmission(
            version_id=version.version_id,
            encrypted_chunk_root=b"r" * 32,
            signature=b"s" * 64,
        ),
        admitted_at=version.created_at,
    )


def make_resolver(
    *,
    obj,
    versions=(),
    index=None,
    chunks=(),
    rebuilder_result=None,
    pending=(),
    pending_head=None,
):
    commitments = VersionCommitmentService()
    rebuilder_result = rebuilder_result or ObjectChunkIndexRebuildResult(
        object_id=OBJECT_ID,
        sequence=obj.head_sequence,
        version_id=obj.head_version_id,
        refs=(),
        checkpoint_sequence=0,
        replayed_versions=0,
        staged=False,
    )
    return VersionChunkRefResolver(
        objects=FakeObjects(obj),
        versions=FakeVersions(versions),
        index=index or FakeIndex(),
        chunks=FakeChunks(chunks),
        rebuilder=FakeRebuilder(rebuilder_result),
        pending_versions=FakePendingVersions(pending),
        pending_heads=FakePendingHeads(pending_head),
        commitment_service=commitments,
        signature_verifier=lambda *_: True,
    )


def test_resolve_committed_head_uses_synchronized_index():
    ref = make_ref()
    version = make_version(make_delta(1, (ref,)))
    obj = Object(
        object_id=OBJECT_ID,
        head_sequence=1,
        head_version_id=version.version_id,
        created_at=0,
        updated_at=100,
    )
    resolver = make_resolver(
        obj=obj,
        versions=(version,),
        index=FakeIndex(sequence=1, refs=(ref,)),
        chunks=(ref.chunk_id,),
    )

    result = resolver.resolve_committed(OBJECT_ID, 1)

    assert result.refs == (ref,)
    assert result.source is ChunkRefResolutionSource.HEAD_INDEX
    assert result.replayed_versions == 0


def test_resolve_committed_head_falls_back_when_index_sequence_is_stale():
    ref = make_ref()
    version = make_version(make_delta(1, (ref,)))
    obj = Object(
        object_id=OBJECT_ID,
        head_sequence=1,
        head_version_id=version.version_id,
        created_at=0,
        updated_at=100,
    )
    rebuilt = ObjectChunkIndexRebuildResult(
        object_id=OBJECT_ID,
        sequence=1,
        version_id=version.version_id,
        refs=(ref,),
        checkpoint_sequence=0,
        replayed_versions=1,
        staged=False,
    )
    resolver = make_resolver(
        obj=obj,
        versions=(version,),
        index=FakeIndex(sequence=0),
        chunks=(ref.chunk_id,),
        rebuilder_result=rebuilt,
    )

    result = resolver.resolve_committed(OBJECT_ID, 1)

    assert result.refs == (ref,)
    assert result.source is ChunkRefResolutionSource.COMMITTED_HISTORY
    assert result.replayed_versions == 1


def test_resolve_committed_rejects_sequence_beyond_head():
    obj = Object(object_id=OBJECT_ID)
    resolver = make_resolver(obj=obj)

    with pytest.raises(Exception):
        resolver.resolve_committed(OBJECT_ID, 1)


def test_resolve_pending_applies_contiguous_deltas_from_empty_object():
    first_ref = make_ref(order_key="a0")
    second_ref = make_ref(order_key="a1")
    commitments = VersionCommitmentService()

    delta1 = make_delta(1, (first_ref,))
    version1 = make_version(delta1, commitments=commitments)
    delta2 = make_delta(
        2,
        (second_ref,),
        version_id=str(uuid4()),
    )
    version2 = make_version(delta2, parent=version1, commitments=commitments)
    pending1 = make_pending(version1, delta1)
    pending2 = make_pending(version2, delta2)

    obj = Object(object_id=OBJECT_ID)
    pending_head = ObjectPendingHead(
        object_id=OBJECT_ID,
        pending_version_id=version2.version_id,
        sequence=2,
    )
    resolver = make_resolver(
        obj=obj,
        pending=(pending1, pending2),
        pending_head=pending_head,
    )

    result = resolver.resolve_pending(OBJECT_ID, 2)

    assert result.refs == (first_ref, second_ref)
    assert result.source is ChunkRefResolutionSource.PENDING_CHAIN
    assert result.applied_pending_versions == 2


def test_resolve_pending_applies_removal_from_prior_pending_version():
    first_ref = make_ref(order_key="a0")
    second_ref = make_ref(order_key="a1")
    commitments = VersionCommitmentService()

    delta1 = make_delta(1, (first_ref, second_ref))
    version1 = make_version(delta1, commitments=commitments)
    delta2 = make_delta(
        2,
        removed=(first_ref.chunk_ref_id,),
        version_id=str(uuid4()),
    )
    version2 = make_version(delta2, parent=version1, commitments=commitments)

    pending1 = make_pending(version1, delta1)
    pending2 = make_pending(version2, delta2)
    resolver = make_resolver(
        obj=Object(object_id=OBJECT_ID),
        pending=(pending1, pending2),
        pending_head=ObjectPendingHead(
            object_id=OBJECT_ID,
            pending_version_id=version2.version_id,
            sequence=2,
        ),
    )

    result = resolver.resolve_pending(OBJECT_ID, 2)

    assert result.refs == (second_ref,)


def test_resolve_pending_rejects_gap_in_pending_chain():
    ref = make_ref()
    commitments = VersionCommitmentService()
    delta1 = make_delta(1, (ref,))
    version1 = make_version(delta1, commitments=commitments)
    pending1 = make_pending(version1, delta1)
    resolver = make_resolver(
        obj=Object(object_id=OBJECT_ID),
        pending=(pending1,),
        pending_head=ObjectPendingHead(
            object_id=OBJECT_ID,
            pending_version_id=str(uuid4()),
            sequence=2,
        ),
    )

    with pytest.raises(VersionChunkRefHistoryError):
        resolver.resolve_pending(OBJECT_ID, 2)


def test_resolve_pending_rejects_invalid_parent_link():
    ref1 = make_ref(order_key="a0")
    ref2 = make_ref(order_key="a1")
    commitments = VersionCommitmentService()
    delta1 = make_delta(1, (ref1,))
    version1 = make_version(delta1, commitments=commitments)
    delta2 = make_delta(2, (ref2,))
    wrong_parent = make_version(make_delta(1, (make_ref(),)), commitments=commitments)
    version2 = make_version(delta2, parent=wrong_parent, commitments=commitments)

    pending1 = make_pending(version1, delta1)
    pending2 = make_pending(version2, delta2)
    resolver = make_resolver(
        obj=Object(object_id=OBJECT_ID),
        pending=(pending1, pending2),
        pending_head=ObjectPendingHead(
            object_id=OBJECT_ID,
            pending_version_id=version2.version_id,
            sequence=2,
        ),
    )

    with pytest.raises(VersionChunkRefHistoryError):
        resolver.resolve_pending(OBJECT_ID, 2)


def test_resolve_pending_rejects_non_pending_commit_state():
    ref = make_ref()
    commitments = VersionCommitmentService()
    delta = make_delta(1, (ref,))
    version = make_version(delta, commitments=commitments)
    pending = replace(
        make_pending(version, delta),
        commit_status=PendingCommitStatus.CANCELLED,
    )
    resolver = make_resolver(
        obj=Object(object_id=OBJECT_ID),
        pending=(pending,),
        pending_head=ObjectPendingHead(
            object_id=OBJECT_ID,
            pending_version_id=version.version_id,
            sequence=1,
        ),
    )

    with pytest.raises(VersionChunkRefHistoryError):
        resolver.resolve_pending(OBJECT_ID, 1)
