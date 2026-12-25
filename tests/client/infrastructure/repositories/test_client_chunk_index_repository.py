from uuid import uuid4

import pytest

from engram.client.infrastructure.repositories import (
    ClientChunkIdentityConflict,
    RocksDBClientChunkIndexRepository,
)
from engram.client.models import ClientChunkIndexEntry, ClientChunkStatus
from engram.metadata.database import MetadataDB


def make_entry(
    *,
    object_id="object-1",
    chunk_id=None,
    version_id=None,
    content_hash=None,
    plaintext_size=4096,
):
    return ClientChunkIndexEntry(
        object_id=object_id,
        chunk_id=str(uuid4()) if chunk_id is None else chunk_id,
        content_hash=b"c" * 32 if content_hash is None else content_hash,
        plaintext_size=plaintext_size,
        origin_version_id=str(uuid4()) if version_id is None else version_id,
        status=ClientChunkStatus.PENDING,
        created_at=100,
        accepted_at=110,
    )


@pytest.fixture
def client_db(tmp_path):
    db = MetadataDB(tmp_path / "client" / "metadata")
    try:
        yield db
    finally:
        db.close()


def test_register_and_lookup_by_dedup_identity(client_db):
    repository = RocksDBClientChunkIndexRepository(client_db)
    entry = make_entry()

    assert repository.register_accepted(entry) == entry
    assert repository.get(entry.object_id, entry.content_hash, entry.plaintext_size) == entry
    assert repository.get_by_chunk_id(entry.object_id, entry.chunk_id) == entry


def test_register_is_idempotent(client_db):
    repository = RocksDBClientChunkIndexRepository(client_db)
    entry = make_entry()

    assert repository.register_accepted(entry) == entry
    assert repository.register_accepted(entry) == entry
    assert repository.get(entry.object_id, entry.content_hash, entry.plaintext_size) == entry


def test_dedup_identity_is_object_scoped(client_db):
    repository = RocksDBClientChunkIndexRepository(client_db)
    first = make_entry(object_id="object-A")
    second = make_entry(object_id="object-B", content_hash=first.content_hash)

    repository.register_accepted(first)
    repository.register_accepted(second)

    assert repository.get("object-A", first.content_hash, first.plaintext_size) == first
    assert repository.get("object-B", second.content_hash, second.plaintext_size) == second


def test_rejects_two_reusable_chunks_for_same_dedup_identity(client_db):
    repository = RocksDBClientChunkIndexRepository(client_db)
    first = make_entry()
    second = make_entry(
        content_hash=first.content_hash,
        plaintext_size=first.plaintext_size,
    )

    repository.register_accepted(first)
    with pytest.raises(ClientChunkIdentityConflict):
        repository.register_accepted(second)


def test_mark_committed_preserves_first_commit_timestamp(client_db):
    repository = RocksDBClientChunkIndexRepository(client_db)
    entry = make_entry()
    repository.register_accepted(entry)

    repository.mark_committed(entry.object_id, entry.chunk_id, 120)
    repository.mark_committed(entry.object_id, entry.chunk_id, 130)

    actual = repository.get_by_chunk_id(entry.object_id, entry.chunk_id)
    assert actual.status is ClientChunkStatus.COMMITTED
    assert actual.committed_at == 120
    assert repository.get(entry.object_id, entry.content_hash, entry.plaintext_size) == actual


def test_mark_committed_by_version_updates_all_entries(client_db):
    repository = RocksDBClientChunkIndexRepository(client_db)
    version_id = str(uuid4())
    entries = [
        make_entry(version_id=version_id, content_hash=bytes([i]) * 32)
        for i in (1, 2, 3)
    ]
    for entry in entries:
        repository.register_accepted(entry)

    repository.mark_committed_by_version("object-1", version_id, 120)

    for entry in entries:
        actual = repository.get_by_chunk_id(entry.object_id, entry.chunk_id)
        assert actual.status is ClientChunkStatus.COMMITTED
        assert actual.committed_at == 120


def test_invalidate_removes_dedup_visibility_but_retains_primary_record(client_db):
    repository = RocksDBClientChunkIndexRepository(client_db)
    entry = make_entry()
    repository.register_accepted(entry)

    repository.invalidate_by_version(entry.object_id, entry.origin_version_id)

    assert repository.get(entry.object_id, entry.content_hash, entry.plaintext_size) is None
    actual = repository.get_by_chunk_id(entry.object_id, entry.chunk_id)
    assert actual.status is ClientChunkStatus.INVALID
    assert actual.origin_version_id == entry.origin_version_id


def test_invalid_is_terminal_and_cannot_be_resurrected(client_db):
    repository = RocksDBClientChunkIndexRepository(client_db)
    entry = make_entry()
    repository.register_accepted(entry)
    repository.invalidate_by_version(entry.object_id, entry.origin_version_id)

    replayed = repository.register_accepted(entry)

    assert replayed.status is ClientChunkStatus.INVALID
    assert repository.get(entry.object_id, entry.content_hash, entry.plaintext_size) is None
    repository.mark_committed(entry.object_id, entry.chunk_id, 120)
    assert repository.get_by_chunk_id(entry.object_id, entry.chunk_id).status is ClientChunkStatus.INVALID


def test_invalidated_dedup_identity_can_be_registered_with_new_chunk_id(client_db):
    repository = RocksDBClientChunkIndexRepository(client_db)
    first = make_entry()
    repository.register_accepted(first)
    repository.invalidate_by_version(first.object_id, first.origin_version_id)

    replacement = make_entry(
        object_id=first.object_id,
        content_hash=first.content_hash,
        plaintext_size=first.plaintext_size,
    )
    repository.register_accepted(replacement)

    assert repository.get(first.object_id, first.content_hash, first.plaintext_size) == replacement
    assert repository.get_by_chunk_id(first.object_id, first.chunk_id).status is ClientChunkStatus.INVALID


def test_chunk_from_another_object_is_not_visible(client_db):
    repository = RocksDBClientChunkIndexRepository(client_db)
    entry = make_entry()
    repository.register_accepted(entry)

    assert repository.get("different-object", entry.content_hash, entry.plaintext_size) is None
    assert repository.get_by_chunk_id("different-object", entry.chunk_id) is None


def test_version_transition_is_object_scoped(client_db):
    repository = RocksDBClientChunkIndexRepository(client_db)
    version_id = str(uuid4())
    first = make_entry(object_id="object-A", version_id=version_id)
    second = make_entry(object_id="object-B", version_id=version_id)
    repository.register_accepted(first)
    repository.register_accepted(second)

    repository.invalidate_by_version("object-A", version_id)

    assert repository.get_by_chunk_id("object-A", first.chunk_id).status is ClientChunkStatus.INVALID
    assert repository.get_by_chunk_id("object-B", second.chunk_id).status is ClientChunkStatus.PENDING


def test_invalidation_does_not_revoke_committed_entry(client_db):
    repository = RocksDBClientChunkIndexRepository(client_db)
    entry = make_entry()
    repository.register_accepted(entry)
    repository.mark_committed(entry.object_id, entry.chunk_id, 120)

    repository.invalidate_by_version(entry.object_id, entry.origin_version_id)

    actual = repository.get(entry.object_id, entry.content_hash, entry.plaintext_size)
    assert actual.status is ClientChunkStatus.COMMITTED
    assert actual.committed_at == 120
