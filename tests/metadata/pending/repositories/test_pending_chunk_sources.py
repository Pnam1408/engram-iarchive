from uuid import uuid4

import pytest

from engram.metadata.database import ColumnFamily, MetadataDB, KeyCodec
from engram.metadata.database.serialization import serialize
from engram.metadata.pending.models import PendingChunkSource
from engram.metadata.pending.repositories import PendingChunkSourceRepository
from engram.metadata.repositories import CorruptMetadataError


@pytest.fixture
def db(tmp_path):
    database = MetadataDB(tmp_path / "metadata")
    yield database
    database.close()


@pytest.fixture
def repository(db):
    return PendingChunkSourceRepository(db)


def make_source(
    object_id="object-1",
    chunk_id=None,
    source_version_id=None,
):
    return PendingChunkSource(
        object_id=object_id,
        chunk_id=chunk_id or str(uuid4()),
        source_version_id=source_version_id or str(uuid4()),
    )


def persist(repository, db, source):
    batch = db.batch()
    repository.put(source, batch)
    batch.commit()


def read_raw(db, column_family, key):
    return db.get(column_family, key)


# ------------------------------------------------------------------
# Put
# ------------------------------------------------------------------


def test_put_persists_primary_and_secondary_index(db, repository):
    source = make_source()

    persist(repository, db, source)

    primary_key = KeyCodec.pending_chunk_source_key(
        source.object_id,
        source.chunk_id,
        source.source_version_id,
    )
    index_key = KeyCodec.pending_chunk_source_index_key(
        source.object_id,
        source.source_version_id,
        source.chunk_id,
    )

    assert (
        read_raw(
            db,
            ColumnFamily.PENDING_CHUNK_SOURCES,
            primary_key,
        )
        is not None
    )

    assert (
        read_raw(
            db,
            ColumnFamily.PENDING_CHUNK_SOURCE_INDEX,
            index_key,
        )
        is not None
    )


def test_put_is_idempotent_for_existing_source(db, repository):
    source = make_source()

    persist(repository, db, source)

    batch = db.batch()
    repository.put(source, batch)
    batch.commit()

    assert repository.list_sources(
        source.object_id,
        source.chunk_id,
    ) == (source,)


def test_put_requires_pending_chunk_source(db, repository):
    batch = db.batch()

    with pytest.raises(TypeError):
        repository.put(object(), batch)


def test_put_requires_batch(repository):
    source = make_source()

    with pytest.raises(TypeError):
        repository.put(source, None)


def test_put_rejects_primary_without_secondary_index(db, repository):
    source = make_source()

    primary_key = KeyCodec.pending_chunk_source_key(
        source.object_id,
        source.chunk_id,
        source.source_version_id,
    )

    db.put(
        ColumnFamily.PENDING_CHUNK_SOURCES,
        primary_key,
        serialize(
            {
                "object_id": source.object_id,
                "chunk_id": source.chunk_id,
                "source_version_id": source.source_version_id,
            }
        ),
    )

    with pytest.raises(CorruptMetadataError):
        repository.put(source, db.batch())


def test_put_rejects_secondary_index_without_primary(db, repository):
    source = make_source()

    index_key = KeyCodec.pending_chunk_source_index_key(
        source.object_id,
        source.source_version_id,
        source.chunk_id,
    )

    db.put(
        ColumnFamily.PENDING_CHUNK_SOURCE_INDEX,
        index_key,
        serialize(
            {
                "object_id": source.object_id,
                "chunk_id": source.chunk_id,
                "source_version_id": source.source_version_id,
            }
        ),
    )

    with pytest.raises(CorruptMetadataError):
        repository.put(source, db.batch())


# ------------------------------------------------------------------
# list_sources
# ------------------------------------------------------------------


def test_list_sources_returns_all_sources_for_chunk(db, repository):
    object_id = "object-1"
    chunk_id = str(uuid4())

    sources = [
        make_source(object_id, chunk_id),
        make_source(object_id, chunk_id),
        make_source(object_id, chunk_id),
    ]

    for source in sources:
        persist(repository, db, source)

    result = repository.list_sources(object_id, chunk_id)

    assert result == tuple(sorted(sources, key=lambda item: item.source_version_id))


def test_list_sources_returns_empty_tuple_when_not_found(repository):
    result = repository.list_sources(
        "object-1",
        str(uuid4()),
    )

    assert result == ()


def test_list_sources_does_not_mix_objects(db, repository):
    chunk_id = str(uuid4())

    source_a = make_source("object-A", chunk_id)
    source_b = make_source("object-B", chunk_id)

    persist(repository, db, source_a)
    persist(repository, db, source_b)

    assert repository.list_sources(
        "object-A",
        chunk_id,
    ) == (source_a,)

    assert repository.list_sources(
        "object-B",
        chunk_id,
    ) == (source_b,)


def test_list_sources_detects_missing_secondary_index(db, repository):
    source = make_source()

    primary_key = KeyCodec.pending_chunk_source_key(
        source.object_id,
        source.chunk_id,
        source.source_version_id,
    )

    db.put(
        ColumnFamily.PENDING_CHUNK_SOURCES,
        primary_key,
        serialize(
            {
                "object_id": source.object_id,
                "chunk_id": source.chunk_id,
                "source_version_id": source.source_version_id,
            }
        ),
    )

    with pytest.raises(CorruptMetadataError):
        repository.list_sources(
            source.object_id,
            source.chunk_id,
        )


def test_list_sources_detects_primary_data_mismatch(db, repository):
    source = make_source()

    primary_key = KeyCodec.pending_chunk_source_key(
        source.object_id,
        source.chunk_id,
        source.source_version_id,
    )

    index_key = KeyCodec.pending_chunk_source_index_key(
        source.object_id,
        source.source_version_id,
        source.chunk_id,
    )

    db.put(
        ColumnFamily.PENDING_CHUNK_SOURCES,
        primary_key,
        serialize(
            {
                "object_id": source.object_id,
                "chunk_id": str(uuid4()),
                "source_version_id": source.source_version_id,
            }
        ),
    )

    db.put(
        ColumnFamily.PENDING_CHUNK_SOURCE_INDEX,
        index_key,
        serialize(
            {
                "object_id": source.object_id,
                "chunk_id": source.chunk_id,
                "source_version_id": source.source_version_id,
            }
        ),
    )

    with pytest.raises(CorruptMetadataError):
        repository.list_sources(
            source.object_id,
            source.chunk_id,
        )


# ------------------------------------------------------------------
# list_by_source
# ------------------------------------------------------------------


def test_list_by_source_returns_all_chunks(db, repository):
    object_id = "object-1"
    version_id = str(uuid4())

    sources = [
        make_source(object_id, source_version_id=version_id),
        make_source(object_id, source_version_id=version_id),
        make_source(object_id, source_version_id=version_id),
    ]

    for source in sources:
        persist(repository, db, source)

    result = repository.list_by_source(object_id, version_id)

    assert result == tuple(sorted(sources, key=lambda item: item.chunk_id))


def test_list_by_source_returns_empty_tuple_when_not_found(repository):
    result = repository.list_by_source(
        "object-1",
        str(uuid4()),
    )

    assert result == ()


def test_list_by_source_does_not_mix_versions(db, repository):
    object_id = "object-1"
    chunk_id = str(uuid4())

    source_a = make_source(
        object_id,
        chunk_id,
        str(uuid4()),
    )
    source_b = make_source(
        object_id,
        chunk_id,
        str(uuid4()),
    )

    persist(repository, db, source_a)
    persist(repository, db, source_b)

    assert repository.list_by_source(
        object_id,
        source_a.source_version_id,
    ) == (source_a,)

    assert repository.list_by_source(
        object_id,
        source_b.source_version_id,
    ) == (source_b,)


def test_list_by_source_detects_missing_primary_record(db, repository):
    source = make_source()

    index_key = KeyCodec.pending_chunk_source_index_key(
        source.object_id,
        source.source_version_id,
        source.chunk_id,
    )

    db.put(
        ColumnFamily.PENDING_CHUNK_SOURCE_INDEX,
        index_key,
        serialize(
            {
                "object_id": source.object_id,
                "chunk_id": source.chunk_id,
                "source_version_id": source.source_version_id,
            }
        ),
    )

    with pytest.raises(CorruptMetadataError):
        repository.list_by_source(
            source.object_id,
            source.source_version_id,
        )


def test_list_by_source_detects_index_value_mismatch(db, repository):
    source = make_source()

    index_key = KeyCodec.pending_chunk_source_index_key(
        source.object_id,
        source.source_version_id,
        source.chunk_id,
    )

    db.put(
        ColumnFamily.PENDING_CHUNK_SOURCE_INDEX,
        index_key,
        serialize(
            {
                "object_id": source.object_id,
                "chunk_id": str(uuid4()),
                "source_version_id": source.source_version_id,
            }
        ),
    )

    with pytest.raises(CorruptMetadataError):
        repository.list_by_source(
            source.object_id,
            source.source_version_id,
        )


# ------------------------------------------------------------------
# Delete
# ------------------------------------------------------------------


def test_delete_removes_primary_and_secondary_index(db, repository):
    source = make_source()
    persist(repository, db, source)

    batch = db.batch()
    repository.delete(
        source.object_id,
        source.chunk_id,
        source.source_version_id,
        batch,
    )
    batch.commit()

    assert (
        repository.list_sources(
            source.object_id,
            source.chunk_id,
        )
        == ()
    )

    assert (
        repository.list_by_source(
            source.object_id,
            source.source_version_id,
        )
        == ()
    )


def test_delete_non_existing_source_is_idempotent(db, repository):
    source = make_source()

    batch = db.batch()
    repository.delete(
        source.object_id,
        source.chunk_id,
        source.source_version_id,
        batch,
    )
    batch.commit()

    assert (
        repository.list_sources(
            source.object_id,
            source.chunk_id,
        )
        == ()
    )


def test_delete_detects_inconsistent_primary_and_index(db, repository):
    source = make_source()

    primary_key = KeyCodec.pending_chunk_source_key(
        source.object_id,
        source.chunk_id,
        source.source_version_id,
    )

    db.put(
        ColumnFamily.PENDING_CHUNK_SOURCES,
        primary_key,
        serialize(
            {
                "object_id": source.object_id,
                "chunk_id": source.chunk_id,
                "source_version_id": source.source_version_id,
            }
        ),
    )

    batch = db.batch()

    with pytest.raises(CorruptMetadataError):
        repository.delete(
            source.object_id,
            source.chunk_id,
            source.source_version_id,
            batch,
        )


def test_delete_by_source_removes_all_source_entries(db, repository):
    object_id = "object-1"
    version_id = str(uuid4())

    sources = [make_source(object_id, source_version_id=version_id) for _ in range(5)]

    for source in sources:
        persist(repository, db, source)

    another_source = make_source(object_id)
    persist(repository, db, another_source)

    batch = db.batch()
    repository.delete_by_source(
        object_id,
        version_id,
        batch,
    )
    batch.commit()

    assert repository.list_by_source(object_id, version_id) == ()

    assert repository.list_sources(
        another_source.object_id,
        another_source.chunk_id,
    ) == (another_source,)


def test_delete_by_source_requires_batch(repository):
    with pytest.raises(TypeError):
        repository.delete_by_source(
            "object-1",
            str(uuid4()),
            None,
        )


# ------------------------------------------------------------------
# Batch behavior
# ------------------------------------------------------------------


def test_put_does_not_persist_until_batch_commit(db, repository):
    source = make_source()

    batch = db.batch()
    repository.put(source, batch)

    assert (
        repository.list_sources(
            source.object_id,
            source.chunk_id,
        )
        == ()
    )

    batch.commit()

    assert repository.list_sources(
        source.object_id,
        source.chunk_id,
    ) == (source,)


def test_delete_does_not_persist_until_batch_commit(db, repository):
    source = make_source()
    persist(repository, db, source)

    batch = db.batch()
    repository.delete(
        source.object_id,
        source.chunk_id,
        source.source_version_id,
        batch,
    )

    assert repository.list_sources(
        source.object_id,
        source.chunk_id,
    ) == (source,)

    batch.commit()

    assert (
        repository.list_sources(
            source.object_id,
            source.chunk_id,
        )
        == ()
    )


def test_batch_commit_is_atomic_across_column_families(db, repository):
    source = make_source()

    batch = db.batch()
    repository.put(source, batch)
    batch.commit()

    primary_key = KeyCodec.pending_chunk_source_key(
        source.object_id,
        source.chunk_id,
        source.source_version_id,
    )

    index_key = KeyCodec.pending_chunk_source_index_key(
        source.object_id,
        source.source_version_id,
        source.chunk_id,
    )

    assert (
        db.get(
            ColumnFamily.PENDING_CHUNK_SOURCES,
            primary_key,
        )
        is not None
    )

    assert (
        db.get(
            ColumnFamily.PENDING_CHUNK_SOURCE_INDEX,
            index_key,
        )
        is not None
    )


# ------------------------------------------------------------------
# Persistence
# ------------------------------------------------------------------


def test_pending_chunk_sources_survive_database_reopen(tmp_path):
    path = tmp_path / "metadata"
    source = make_source()

    db = MetadataDB(path)
    repository = PendingChunkSourceRepository(db)

    persist(repository, db, source)
    db.close()

    reopened_db = MetadataDB(path)

    try:
        reopened_repository = PendingChunkSourceRepository(reopened_db)

        assert reopened_repository.list_sources(
            source.object_id,
            source.chunk_id,
        ) == (source,)

        assert reopened_repository.list_by_source(
            source.object_id,
            source.source_version_id,
        ) == (source,)

    finally:
        reopened_db.close()
