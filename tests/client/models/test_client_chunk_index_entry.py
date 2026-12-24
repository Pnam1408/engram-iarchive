from uuid import uuid4

import pytest

from engram.client.models import ClientChunkIndexEntry, ClientChunkStatus


def _entry(**overrides):
    values = dict(
        object_id="object-1",
        chunk_id=str(uuid4()),
        content_hash=b"x" * 32,
        plaintext_size=10,
        origin_version_id=str(uuid4()),
        status=ClientChunkStatus.PENDING,
        created_at=10,
        accepted_at=11,
    )
    values.update(overrides)
    return ClientChunkIndexEntry(**values)


def test_pending_entry_requires_acceptance_timestamp() -> None:
    with pytest.raises(ValueError, match="require accepted_at"):
        _entry(accepted_at=None)


def test_committed_entry_requires_both_lifecycle_timestamps() -> None:
    with pytest.raises(ValueError, match="requires accepted_at and committed_at"):
        _entry(status=ClientChunkStatus.COMMITTED, committed_at=None)


def test_committed_entry_accepts_ordered_timestamps() -> None:
    entry = _entry(
        status=ClientChunkStatus.COMMITTED,
        committed_at=12,
    )
    assert entry.status is ClientChunkStatus.COMMITTED


def test_entry_rejects_non_sha256_sized_hash() -> None:
    with pytest.raises(ValueError, match="exactly 32 bytes"):
        _entry(content_hash=b"short")


def test_entry_rejects_commit_before_acceptance() -> None:
    with pytest.raises(ValueError, match="not be earlier than accepted_at"):
        _entry(status=ClientChunkStatus.COMMITTED, committed_at=10)
