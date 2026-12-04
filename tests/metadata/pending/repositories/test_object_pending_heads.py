from uuid import uuid4

import pytest

from engram.application.models import ObjectPendingHead
from engram.metadata.database import ColumnFamily, KeyCodec, MetadataDB
from engram.metadata.database.serialization import serialize
from engram.metadata.pending.repositories.object_pending_heads import (
    ObjectPendingHeadConflictError,
    ObjectPendingHeadRepository,
)
from engram.metadata.pending.repositories.pending_versions import (
    PendingVersionRepository,
)
from engram.metadata.repositories import CorruptMetadataError


@pytest.fixture
def db(tmp_path):
    database = MetadataDB(tmp_path / "metadata.db")
    try:
        yield database
    finally:
        database.close()


def make_head(sequence=1, object_id="object-A"):
    return ObjectPendingHead(
        object_id=object_id,
        pending_version_id=str(uuid4()),
        sequence=sequence,
    )


def test_object_pending_head_repository_round_trip(db):
    repo = ObjectPendingHeadRepository(db)
    head = make_head()

    with db.batch() as batch:
        repo.stage_update(head, expected_head=None, batch=batch)
        batch.commit()

    assert repo.get("object-A") == head


def test_object_pending_head_repository_missing_returns_none(db):
    repo = ObjectPendingHeadRepository(db)

    assert repo.get("missing") is None


def test_object_pending_head_repository_uncommitted_write_is_invisible(db):
    repo = ObjectPendingHeadRepository(db)
    head = make_head()

    with db.batch() as batch:
        repo.stage_update(head, expected_head=None, batch=batch)

    assert repo.get("object-A") is None


def test_object_pending_head_repository_updates_existing_head(db):
    repo = ObjectPendingHeadRepository(db)
    first = make_head(sequence=1)
    second = make_head(sequence=2)

    with db.batch() as batch:
        repo.stage_update(first, expected_head=None, batch=batch)
        batch.commit()

    with db.batch() as batch:
        repo.stage_update(second, expected_head=first, batch=batch)
        batch.commit()

    assert repo.get("object-A") == second


def test_object_pending_head_repository_rejects_stale_expected_head(db):
    repo = ObjectPendingHeadRepository(db)
    first = make_head(sequence=1)
    second = make_head(sequence=2)
    stale = make_head(sequence=1)

    with db.batch() as batch:
        repo.stage_update(first, expected_head=None, batch=batch)
        batch.commit()

    with db.batch() as batch:
        repo.stage_update(second, expected_head=first, batch=batch)
        batch.commit()

    with db.batch() as batch:
        with pytest.raises(ObjectPendingHeadConflictError):
            repo.stage_update(
                make_head(sequence=3),
                expected_head=stale,
                batch=batch,
            )


def test_object_pending_head_repository_rejects_non_increasing_sequence(db):
    repo = ObjectPendingHeadRepository(db)
    first = make_head(sequence=2)
    second = make_head(sequence=2)

    with db.batch() as batch:
        repo.stage_update(first, expected_head=None, batch=batch)
        batch.commit()

    with db.batch() as batch:
        with pytest.raises(ValueError):
            repo.stage_update(second, expected_head=first, batch=batch)


def test_object_pending_head_repository_rejects_different_object(db):
    repo = ObjectPendingHeadRepository(db)
    first = make_head(sequence=1, object_id="object-A")
    second = make_head(sequence=2, object_id="object-B")

    with db.batch() as batch:
        with pytest.raises(ValueError):
            repo.stage_update(second, expected_head=first, batch=batch)


def test_object_pending_head_repository_delete(db):
    repo = ObjectPendingHeadRepository(db)
    head = make_head()

    with db.batch() as batch:
        repo.stage_update(head, expected_head=None, batch=batch)
        batch.commit()

    with db.batch() as batch:
        repo.delete(
            "object-A",
            expected_head=head,
            batch=batch,
        )
        batch.commit()

    assert repo.get("object-A") is None


def test_object_pending_head_repository_delete_rejects_stale_head(db):
    repo = ObjectPendingHeadRepository(db)
    first = make_head(sequence=1)
    second = make_head(sequence=2)

    with db.batch() as batch:
        repo.stage_update(first, expected_head=None, batch=batch)
        batch.commit()

    with db.batch() as batch:
        repo.stage_update(second, expected_head=first, batch=batch)
        batch.commit()

    with db.batch() as batch:
        with pytest.raises(ObjectPendingHeadConflictError):
            repo.delete(
                "object-A",
                expected_head=first,
                batch=batch,
            )


def test_object_pending_head_repository_detects_key_value_mismatch(db):
    repo = ObjectPendingHeadRepository(db)
    wrong = make_head(object_id="object-B")

    db.put(
        ColumnFamily.OBJECT_PENDING_HEADS,
        KeyCodec.object_pending_head_key("object-A"),
        serialize(
            {
                "object_id": wrong.object_id,
                "pending_version_id": wrong.pending_version_id,
                "sequence": wrong.sequence,
            }
        ),
    )

    with pytest.raises(CorruptMetadataError):
        repo.get("object-A")


def test_object_pending_head_repository_rejects_invalid_record(db):
    repo = ObjectPendingHeadRepository(db)

    db.put(
        ColumnFamily.OBJECT_PENDING_HEADS,
        KeyCodec.object_pending_head_key("object-A"),
        b"{not-json",
    )

    with pytest.raises(CorruptMetadataError):
        repo.get("object-A")
