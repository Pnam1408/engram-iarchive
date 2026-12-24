from uuid import uuid4

import pytest

from engram.client.models import ClientObjectState, ClientPendingVersion
from engram.metadata.logical.models import ChunkRef, Version


def _version(*, sequence: int, parent_version_id: str | None, object_id: str = "object-1") -> Version:
    return Version(
        version_id=str(uuid4()),
        object_id=object_id,
        sequence=sequence,
        parent_version_id=parent_version_id,
        delta_root=b"d" * 32,
        previous_version_hash=None if sequence == 1 else b"p" * 32,
        codec="test-codec",
        writer_public_key=b"public-key",
        signature=b"signature",
        created_at=10 + sequence,
    )


def _ref(order_key: str = "a0") -> ChunkRef:
    return ChunkRef(
        chunk_ref_id=str(uuid4()),
        chunk_id=str(uuid4()),
        order_key=order_key,
    )


def test_empty_object_state_has_sequence_zero() -> None:
    state = ClientObjectState(
        object_id="object-1",
        committed_head_version=None,
        committed_chunk_refs=(),
        pending_versions=(),
    )
    assert state.logical_head_version is None
    assert state.logical_head_chunk_refs == ()
    assert state.logical_head_sequence == 0


def test_logical_head_uses_last_pending_version() -> None:
    committed = _version(sequence=1, parent_version_id=None)
    pending = _version(sequence=2, parent_version_id=committed.version_id)
    refs = (_ref("a0"), _ref("a1"))
    state = ClientObjectState(
        object_id="object-1",
        committed_head_version=committed,
        committed_chunk_refs=(_ref("a0"),),
        pending_versions=(ClientPendingVersion(pending, refs, accepted_at=20),),
    )
    assert state.logical_head_version == pending
    assert state.logical_head_chunk_refs == refs
    assert state.logical_head_sequence == 2


def test_pending_chain_must_have_contiguous_sequence_and_parent() -> None:
    committed = _version(sequence=1, parent_version_id=None)
    wrong_parent = _version(sequence=2, parent_version_id=str(uuid4()))
    with pytest.raises(ValueError, match="parent"):
        ClientObjectState(
            object_id="object-1",
            committed_head_version=committed,
            committed_chunk_refs=(),
            pending_versions=(
                ClientPendingVersion(wrong_parent, (), accepted_at=20),
            ),
        )


def test_pending_chain_supports_multiple_consecutive_versions() -> None:
    committed = _version(sequence=1, parent_version_id=None)
    pending_2 = _version(sequence=2, parent_version_id=committed.version_id)
    pending_3 = _version(sequence=3, parent_version_id=pending_2.version_id)
    state = ClientObjectState(
        object_id="object-1",
        committed_head_version=committed,
        committed_chunk_refs=(),
        pending_versions=(
            ClientPendingVersion(pending_2, (), accepted_at=20),
            ClientPendingVersion(pending_3, (), accepted_at=30),
        ),
    )
    assert state.logical_head_version == pending_3
    assert state.logical_head_sequence == 3


def test_state_rejects_version_from_another_object() -> None:
    other = _version(sequence=1, parent_version_id=None, object_id="other-object")
    with pytest.raises(ValueError, match="another Object"):
        ClientObjectState("object-1", other, (), ())


def test_pending_version_rejects_unsorted_chunk_refs() -> None:
    version = _version(sequence=1, parent_version_id=None)
    with pytest.raises(ValueError, match="ordered by order_key"):
        ClientPendingVersion(version, (_ref("a1"), _ref("a0")), accepted_at=20)
