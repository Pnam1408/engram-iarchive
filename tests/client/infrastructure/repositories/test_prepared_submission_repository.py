from uuid import uuid4

import pytest

from engram.application.ports.models import (
    EncryptedChunkSubmissionReceipt,
    VersionCandidate,
)
from engram.client.infrastructure.prepared_submission import (
    LocalPreparedSubmissionStore,
)
from engram.client.infrastructure.repositories import (
    PreparedSubmissionRepositoryIntegrityError,
    RocksDBPreparedSubmissionRepository,
)
from engram.client.models import (
    PreparedClientSubmission,
    PreparedSubmissionRejectionStage,
    PreparedSubmissionStatus,
)
from engram.client.contracts.prepared_submission_repository import (
    PreparedSubmissionRepositoryConflict,
)
from engram.contract.storage_submission import StorageSubmission
from engram.metadata.database import MetadataDB
from engram.metadata.logical.models import Version, VersionDelta


def make_prepared(object_id=None, version_id=None):
    object_id = object_id or str(uuid4())
    version_id = version_id or str(uuid4())
    version = Version(
        version_id=version_id,
        object_id=object_id,
        sequence=1,
        parent_version_id=None,
        delta_root=b"d" * 32,
        previous_version_hash=None,
        codec="test-v1",
        writer_public_key=b"pk",
        signature=b"sig",
        created_at=10,
    )
    delta = VersionDelta(
        object_id=object_id,
        version_id=version_id,
        sequence=1,
        added_chunks=(),
        removed_chunk_ref_ids=(),
        created_at=10,
    )
    storage = StorageSubmission(version_id, b"r" * 32, b"s" * 64)
    return PreparedClientSubmission(
        VersionCandidate(version, delta, storage),
        __import__(
            "engram.application.ports.models", fromlist=["EncryptedChunkSubmission"]
        ).EncryptedChunkSubmission(delta, storage, ()),
    )


@pytest.fixture
def repository(tmp_path):
    db = MetadataDB(tmp_path / "client-db")
    store = LocalPreparedSubmissionStore(tmp_path / "prepared-payloads")
    repo = RocksDBPreparedSubmissionRepository(db, store)
    yield repo
    db.close()


def test_save_get_and_idempotency(repository):
    prepared = make_prepared()
    first = repository.save_prepared(prepared, created_at=11)
    second = repository.save_prepared(prepared, created_at=99)
    assert first == second
    loaded = repository.get(prepared.candidate.version.object_id, prepared.version_id)
    assert loaded == first
    assert loaded.prepared == prepared


def test_same_version_different_payload_conflicts(repository):
    prepared = make_prepared()
    repository.save_prepared(prepared, created_at=11)
    changed = make_prepared(prepared.candidate.version.object_id, prepared.version_id)
    # Change a signed immutable field while preserving the VersionID.
    version = changed.candidate.version
    changed_version = Version(
        version_id=version.version_id,
        object_id=version.object_id,
        sequence=1,
        parent_version_id=None,
        delta_root=b"x" * 32,
        previous_version_hash=None,
        codec=version.codec,
        writer_public_key=version.writer_public_key,
        signature=version.signature,
        created_at=version.created_at,
    )
    candidate = VersionCandidate(
        changed_version, changed.candidate.delta, changed.candidate.storage_submission
    )
    from engram.application.ports.models import EncryptedChunkSubmission

    altered = PreparedClientSubmission(
        candidate,
        EncryptedChunkSubmission(
            changed.candidate.delta, changed.candidate.storage_submission, ()
        ),
    )
    with pytest.raises(PreparedSubmissionRepositoryConflict):
        repository.save_prepared(altered, created_at=11)


def test_lifecycle_cas_and_resume(repository):
    prepared = make_prepared()
    record = repository.save_prepared(prepared, created_at=11)
    record = repository.transition(
        record.object_id,
        record.version_id,
        expected_status=PreparedSubmissionStatus.PREPARED,
        expected_revision=0,
        new_status=PreparedSubmissionStatus.ADMITTED,
        updated_at=12,
    )
    receipt = EncryptedChunkSubmissionReceipt(
        version_id=record.version_id,
        submitted_chunk_ids=frozenset(),
        accepted_chunk_count=0,
        ciphertext_verified=True,
        availability_satisfied=True,
        forwarded_to_generation=False,
    )
    record = repository.transition(
        record.object_id,
        record.version_id,
        expected_status=PreparedSubmissionStatus.ADMITTED,
        expected_revision=1,
        new_status=PreparedSubmissionStatus.SUBMITTED,
        updated_at=13,
        receipt=receipt,
    )
    assert repository.list_resumable(record.object_id) == (record,)
    record = repository.transition(
        record.object_id,
        record.version_id,
        expected_status=PreparedSubmissionStatus.SUBMITTED,
        expected_revision=2,
        new_status=PreparedSubmissionStatus.RECONCILED,
        updated_at=14,
    )
    assert record.receipt == receipt
    assert repository.list_resumable(record.object_id) == ()
    with pytest.raises(PreparedSubmissionRepositoryConflict):
        repository.transition(
            record.object_id,
            record.version_id,
            expected_status=PreparedSubmissionStatus.SUBMITTED,
            expected_revision=2,
            new_status=PreparedSubmissionStatus.RECONCILED,
            updated_at=15,
        )


def test_rejected_checkpoint(repository):
    prepared = make_prepared()
    record = repository.save_prepared(prepared, created_at=11)
    rejected = repository.transition(
        record.object_id,
        record.version_id,
        expected_status=PreparedSubmissionStatus.PREPARED,
        expected_revision=0,
        new_status=PreparedSubmissionStatus.REJECTED,
        updated_at=12,
        rejection_stage=PreparedSubmissionRejectionStage.ADMISSION,
    )
    assert rejected.status is PreparedSubmissionStatus.REJECTED
    assert repository.list_resumable() == ()


def test_missing_payload_is_reported_as_integrity_error(repository, tmp_path):
    prepared = make_prepared()
    repository.save_prepared(prepared, created_at=11)
    # Remove the bundle's manifest, leaving the RocksDB record intact.
    import hashlib

    object_key = hashlib.sha256(
        prepared.candidate.version.object_id.encode()
    ).hexdigest()
    version_key = hashlib.sha256(prepared.version_id.encode()).hexdigest()
    manifest = (
        tmp_path / "prepared-payloads" / object_key / version_key / "manifest.json"
    )
    manifest.unlink()
    with pytest.raises(PreparedSubmissionRepositoryIntegrityError):
        repository.get_by_version_id(prepared.version_id)
