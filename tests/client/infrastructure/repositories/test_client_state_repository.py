from uuid import uuid4

import pytest

from engram.client.contracts.client_state_repository import (
    ClientStateRepositoryConflict,
)
from engram.client.infrastructure.repositories import RocksDBClientStateRepository
from engram.client.models import ClientObjectState, ClientPendingVersion
from engram.metadata.database import MetadataDB
from engram.metadata.logical.models import ChunkRef, Version


def make_version(*, object_id: str, sequence: int, parent_version_id=None) -> Version:
    return Version(
        version_id=str(uuid4()),
        object_id=object_id,
        sequence=sequence,
        parent_version_id=parent_version_id,
        delta_root=b"d" * 32,
        previous_version_hash=None if sequence == 1 else b"p" * 32,
        codec="test-codec/1",
        writer_public_key=b"public-key",
        signature=b"signature",
        created_at=100 + sequence,
    )


def make_state(object_id: str, revision: int = 0) -> ClientObjectState:
    return ClientObjectState(
        object_id=object_id,
        committed_head_version=None,
        committed_chunk_refs=(),
        pending_versions=(),
        revision=revision,
    )


@pytest.fixture
def client_db(tmp_path):
    db = MetadataDB(tmp_path / "client-metadata")
    try:
        yield db
    finally:
        db.close()


def test_save_and_get_initial_state(client_db):
    repo = RocksDBClientStateRepository(client_db)
    state = make_state("object-1")

    repo.save(state)

    assert repo.get("object-1") == state


def test_save_rejects_existing_state(client_db):
    repo = RocksDBClientStateRepository(client_db)
    state = make_state("object-1")
    repo.save(state)

    with pytest.raises(ClientStateRepositoryConflict):
        repo.save(state)


def test_save_requires_initial_revision_zero(client_db):
    repo = RocksDBClientStateRepository(client_db)

    with pytest.raises(ValueError, match="revision must be 0"):
        repo.save(make_state("object-1", revision=1))


def test_replace_uses_revision_compare_and_swap(client_db):
    repo = RocksDBClientStateRepository(client_db)
    repo.save(make_state("object-1", revision=0))
    replacement = make_state("object-1", revision=1)

    repo.replace(replacement, expected_revision=0)

    assert repo.get("object-1") == replacement


def test_replace_rejects_stale_revision_without_mutation(client_db):
    repo = RocksDBClientStateRepository(client_db)
    initial = make_state("object-1", revision=0)
    repo.save(initial)

    with pytest.raises(ClientStateRepositoryConflict, match="revision conflict"):
        repo.replace(make_state("object-1", revision=2), expected_revision=1)

    assert repo.get("object-1") == initial


def test_replace_rejects_missing_state(client_db):
    repo = RocksDBClientStateRepository(client_db)

    with pytest.raises(ClientStateRepositoryConflict, match="does not exist"):
        repo.replace(make_state("object-1", revision=1), expected_revision=0)


def test_replace_requires_next_revision(client_db):
    repo = RocksDBClientStateRepository(client_db)
    repo.save(make_state("object-1", revision=0))

    with pytest.raises(ValueError, match=r"expected_revision \+ 1"):
        repo.replace(make_state("object-1", revision=3), expected_revision=0)


def test_nested_state_round_trips_across_database_reopen(tmp_path):
    db_path = tmp_path / "client-metadata"
    object_id = "object-with-history"
    committed = make_version(object_id=object_id, sequence=1)
    pending = make_version(
        object_id=object_id,
        sequence=2,
        parent_version_id=committed.version_id,
    )
    committed_ref = ChunkRef(
        chunk_ref_id=str(uuid4()), chunk_id=str(uuid4()), order_key="a0"
    )
    pending_ref = ChunkRef(
        chunk_ref_id=str(uuid4()), chunk_id=str(uuid4()), order_key="a0"
    )
    state = ClientObjectState(
        object_id=object_id,
        committed_head_version=committed,
        committed_chunk_refs=(committed_ref,),
        pending_versions=(
            ClientPendingVersion(
                version=pending,
                resulting_chunk_refs=(pending_ref,),
                accepted_at=103,
            ),
        ),
        revision=0,
    )

    db = MetadataDB(db_path)
    try:
        repo = RocksDBClientStateRepository(db)
        repo.save(state)
    finally:
        db.close()

    reopened_db = MetadataDB(db_path)
    try:
        reopened_repo = RocksDBClientStateRepository(reopened_db)
        assert reopened_repo.get(object_id) == state
    finally:
        reopened_db.close()


def test_repository_instances_share_persistence_lock_manager(tmp_path):
    db = MetadataDB(tmp_path / "client-metadata")
    try:
        first = RocksDBClientStateRepository(db)
        second = RocksDBClientStateRepository(db)
        assert first.lock_manager is second.lock_manager
        state = make_state("object-1")
        first.save(state)
        with pytest.raises(ClientStateRepositoryConflict):
            second.save(state)
    finally:
        db.close()


def test_client_state_is_not_visible_in_separate_application_database(tmp_path):
    client_db = MetadataDB(tmp_path / "client-metadata")
    application_db = MetadataDB(tmp_path / "application-metadata")
    try:
        client_repo = RocksDBClientStateRepository(client_db)
        application_repo = RocksDBClientStateRepository(application_db)
        client_repo.save(make_state("object-1"))

        assert client_repo.get("object-1") is not None
        assert application_repo.get("object-1") is None
    finally:
        client_db.close()
        application_db.close()
