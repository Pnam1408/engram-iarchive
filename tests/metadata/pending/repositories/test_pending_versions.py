from uuid import uuid4

import pytest

from engram.application.models import (
    PendingVersion,
    CiphertextStatus,
    PendingStorageStatus,
    PendingCommitStatus,
)
from engram.contract import StorageSubmission
from engram.application.models.object_pending_head import ObjectPendingHead
from engram.metadata.database import ColumnFamily, KeyCodec, MetadataDB
from engram.metadata.database.serialization import serialize
from engram.metadata.pending.repositories.object_pending_heads import (
    ObjectPendingHeadRepository,
)
from engram.metadata.pending.repositories.pending_versions import (
    PendingVersionRepository,
)
from engram.metadata.logical.models import Version, VersionDelta, ChunkRef
from engram.metadata.repositories import (
    CorruptMetadataError,
    RecordAlreadyExistsError,
)


@pytest.fixture
def db(tmp_path):
    database = MetadataDB(tmp_path / "metadata.db")
    try:
        yield database
    finally:
        database.close()


def make_version(object_id="object-A", sequence=1, parent_id=None, parent_hash=None):
    return Version(
        version_id=str(uuid4()),
        object_id=object_id,
        sequence=sequence,
        parent_version_id=parent_id,
        delta_root=b"d" * 32,
        previous_version_hash=parent_hash,
        codec="ENGRAM-LOGICAL-METADATA/1",
        writer_public_key=b"public-key",
        signature=b"signature",
        created_at=100 + sequence,
    )


def make_delta(version, added=(), removed=()):
    return VersionDelta(
        object_id=version.object_id,
        version_id=version.version_id,
        sequence=version.sequence,
        added_chunks=tuple(added),
        removed_chunk_ref_ids=tuple(removed),
        created_at=version.created_at,
    )


def make_pending(version=None, admitted_at=200):
    if version is None:
        version = make_version()

    return PendingVersion(
        version=version,
        delta=make_delta(version),
        storage_submission=StorageSubmission(
            version_id=version.version_id,
            encrypted_chunk_root=b"c" * 32,
            signature=b"s" * 64,
        ),
        admitted_at=admitted_at,
        ciphertext_status=CiphertextStatus.NOT_RECEIVED,
        storage_status=PendingStorageStatus.NOT_STARTED,
        commit_status=PendingCommitStatus.PENDING,
    )


def test_pending_version_repository_round_trip(db):
    repo = PendingVersionRepository(db)
    pending = make_pending()

    with db.batch() as batch:
        repo.put(pending, batch)
        batch.commit()

    assert repo.get("object-A", 1) == pending
    assert (
        repo.get_by_version_id(
            "object-A",
            pending.version.version_id,
        )
        == pending
    )


def test_pending_version_repository_missing_returns_none(db):
    repo = PendingVersionRepository(db)

    assert repo.get("object-A", 1) is None
    assert repo.get_by_version_id("object-A", str(uuid4())) is None


def test_pending_version_repository_uncommitted_write_is_invisible(db):
    repo = PendingVersionRepository(db)
    pending = make_pending()

    with db.batch() as batch:
        repo.put(pending, batch)

    assert repo.get("object-A", 1) is None


def test_pending_version_repository_rejects_overwrite(db):
    repo = PendingVersionRepository(db)
    pending = make_pending()

    with db.batch() as batch:
        repo.put(pending, batch)
        batch.commit()

    with db.batch() as batch:
        with pytest.raises(RecordAlreadyExistsError):
            repo.put(pending, batch)


def test_pending_version_repository_rejects_duplicate_version_id(db):
    repo = PendingVersionRepository(db)
    first = make_pending()

    second_version = make_version(
        sequence=2,
        parent_id=str(uuid4()),
        parent_hash=bytes("p" * 32, "utf-8"),
    )
    second_version = Version(
        version_id=first.version.version_id,
        object_id=second_version.object_id,
        sequence=second_version.sequence,
        parent_version_id=second_version.parent_version_id,
        delta_root=second_version.delta_root,
        previous_version_hash=second_version.previous_version_hash,
        codec=second_version.codec,
        writer_public_key=second_version.writer_public_key,
        signature=second_version.signature,
        created_at=second_version.created_at,
    )
    second = make_pending(second_version)

    with db.batch() as batch:
        repo.put(first, batch)
        batch.commit()

    with db.batch() as batch:
        with pytest.raises(RecordAlreadyExistsError):
            repo.put(second, batch)


def test_pending_version_repository_lists_in_sequence_order(db):
    repo = PendingVersionRepository(db)

    v1 = make_version(sequence=1)
    v2 = make_version(
        sequence=2,
        parent_id=v1.version_id,
        parent_hash=bytes("p" * 32, "utf-8"),
    )
    v3 = make_version(
        sequence=3,
        parent_id=v2.version_id,
        parent_hash=bytes("p" * 32, "utf-8"),
    )

    p1 = make_pending(v1)
    p2 = make_pending(v2)
    p3 = make_pending(v3)

    with db.batch() as batch:
        repo.put(p3, batch)
        repo.put(p1, batch)
        repo.put(p2, batch)
        batch.commit()

    assert repo.list_for_object("object-A") == (p1, p2, p3)


def test_pending_version_repository_supports_start_sequence_and_limit(db):
    repo = PendingVersionRepository(db)

    v1 = make_version(sequence=1)
    v2 = make_version(
        sequence=2,
        parent_id=v1.version_id,
        parent_hash=bytes("p" * 32, "utf-8"),
    )
    v3 = make_version(
        sequence=3,
        parent_id=v2.version_id,
        parent_hash=bytes("p" * 32, "utf-8"),
    )

    versions = [v1, v2, v3]
    pending_versions = tuple(make_pending(v) for v in versions)

    with db.batch() as batch:
        for pending in pending_versions:
            repo.put(pending, batch)
        batch.commit()

    assert (
        repo.list_for_object(
            "object-A",
            start_sequence=2,
        )
        == pending_versions[1:]
    )

    assert (
        repo.list_for_object(
            "object-A",
            limit=2,
        )
        == pending_versions[:2]
    )

    assert (
        repo.list_for_object(
            "object-A",
            limit=0,
        )
        == ()
    )


def test_pending_version_repository_rejects_invalid_sequence(db):
    repo = PendingVersionRepository(db)

    with pytest.raises(ValueError):
        repo.get("object-A", 0)

    with pytest.raises(ValueError):
        repo.list_for_object("object-A", start_sequence=0)


def test_pending_version_repository_rejects_invalid_limit(db):
    repo = PendingVersionRepository(db)

    with pytest.raises(ValueError):
        repo.list_for_object("object-A", limit=-1)


def test_pending_version_repository_detects_key_value_mismatch(db):
    repo = PendingVersionRepository(db)
    pending = make_pending(make_version(object_id="object-B", sequence=1))

    db.put(
        ColumnFamily.PENDING_VERSIONS,
        KeyCodec.pending_version_key("object-A", 1),
        serialize(repo._to_dict(pending)),
    )

    with pytest.raises(CorruptMetadataError):
        repo.get("object-A", 1)


def test_pending_version_repository_rejects_invalid_json(db):
    repo = PendingVersionRepository(db)

    db.put(
        ColumnFamily.PENDING_VERSIONS,
        KeyCodec.pending_version_key("object-A", 1),
        b"{not-json",
    )

    with pytest.raises(CorruptMetadataError):
        repo.get("object-A", 1)


def test_pending_version_repository_rejects_invalid_base64(db):
    repo = PendingVersionRepository(db)
    pending = make_pending()
    record = repo._to_dict(pending)
    record["storage_submission"]["encrypted_chunk_root"] = "%%%invalid%%%"

    db.put(
        ColumnFamily.PENDING_VERSIONS,
        KeyCodec.pending_version_key("object-A", 1),
        serialize(record),
    )

    with pytest.raises(CorruptMetadataError):
        repo.get("object-A", 1)


def test_pending_version_repository_rejects_invalid_status(db):
    repo = PendingVersionRepository(db)
    pending = make_pending()
    record = repo._to_dict(pending)
    record["commit_status"] = "UNKNOWN_STATUS"

    db.put(
        ColumnFamily.PENDING_VERSIONS,
        KeyCodec.pending_version_key("object-A", 1),
        serialize(record),
    )

    with pytest.raises(CorruptMetadataError):
        repo.get("object-A", 1)


def test_pending_version_repository_rejects_malformed_storage_submission(db):
    repo = PendingVersionRepository(db)
    pending = make_pending()
    record = repo._to_dict(pending)
    record["storage_submission"] = {
        "version_id": pending.version.version_id,
        "encrypted_chunk_root": "Y2NjYw==",
    }

    db.put(
        ColumnFamily.PENDING_VERSIONS,
        KeyCodec.pending_version_key("object-A", 1),
        serialize(record),
    )

    with pytest.raises(CorruptMetadataError):
        repo.get("object-A", 1)


def test_pending_version_and_head_share_one_atomic_batch(db):
    pending_repo = PendingVersionRepository(db)
    head_repo = ObjectPendingHeadRepository(db)

    pending = make_pending()
    head = ObjectPendingHead(
        object_id=pending.version.object_id,
        pending_version_id=pending.version.version_id,
        sequence=pending.version.sequence,
    )

    with db.batch() as batch:
        pending_repo.put(pending, batch)
        head_repo.stage_update(
            head,
            expected_head=None,
            batch=batch,
        )
        batch.commit()

    assert pending_repo.get("object-A", 1) == pending
    assert head_repo.get("object-A") == head
