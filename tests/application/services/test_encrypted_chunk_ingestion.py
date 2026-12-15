from __future__ import annotations

from dataclasses import replace
from uuid import uuid4
from unittest.mock import Mock

import pytest

from engram.application.coordination import ObjectLockManager
from engram.application.models import (
    CiphertextStatus,
    PendingCommitStatus,
    PendingStorageStatus,
    PendingVersion,
    StorageSubmission,
)
from engram.application.services.encrypted_chunk_ingestion import (
    ChunkAvailabilityError,
    EncryptedChunkIngestionService,
    GenerationIngestionError,
    InvalidEncryptedChunkSubmissionError,
    PendingSubmissionMismatchError,
    PendingVersionNotAdmissibleError,
)
from engram.metadata.logical.models import ChunkRef, Version, VersionDelta
from engram.metadata.logical.services.order_key import OrderKeyService
from engram.processing.artifacts import EncryptedChunk


class FakeBatch:
    def __init__(self) -> None:
        self.committed = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def commit(self) -> None:
        self.committed = True


class FakeMetadataDB:
    def __init__(self) -> None:
        self.batches: list[FakeBatch] = []

    def batch(self) -> FakeBatch:
        batch = FakeBatch()
        self.batches.append(batch)
        return batch


class FakePendingVersionRepository:
    """Small in-memory fake; repository persistence has separate tests."""

    def __init__(self, pending: PendingVersion | None) -> None:
        self.pending = pending
        self.updates: list[dict] = []

    def get(self, object_id: str, sequence: int) -> PendingVersion | None:
        if self.pending is None:
            return None
        if (
            self.pending.version.object_id != object_id
            or self.pending.version.sequence != sequence
        ):
            return None
        return self.pending

    def update_status(
        self,
        object_id: str,
        sequence: int,
        *,
        ciphertext_status=None,
        storage_status=None,
        commit_status=None,
        batch,
    ) -> PendingVersion:
        assert batch is not None
        assert self.pending is not None

        changes = {}
        if ciphertext_status is not None:
            changes["ciphertext_status"] = ciphertext_status
        if storage_status is not None:
            changes["storage_status"] = storage_status
        if commit_status is not None:
            changes["commit_status"] = commit_status

        self.pending = replace(self.pending, **changes)
        self.updates.append(changes)
        return self.pending


@pytest.fixture
def ingestion_setup():
    object_id = "test-object"
    version_id = str(uuid4())
    chunk_id = str(uuid4())
    chunk_ref_id = str(uuid4())

    delta = VersionDelta(
        object_id=object_id,
        version_id=version_id,
        sequence=1,
        added_chunks=(
            ChunkRef(
                chunk_ref_id=chunk_ref_id,
                chunk_id=chunk_id,
                order_key=OrderKeyService().generate_between(None, None),
            ),
        ),
        removed_chunk_ref_ids=(),
        created_at=1_700_000_000_000,
    )

    version = Version(
        version_id=version_id,
        object_id=object_id,
        sequence=1,
        parent_version_id=None,
        delta_root=b"\x11" * 32,
        previous_version_hash=None,
        codec="test-codec-v1",
        writer_public_key=b"test-public-key",
        signature=b"test-version-signature",
        created_at=delta.created_at,
    )

    submission = StorageSubmission(
        version_id=version_id,
        encrypted_chunk_root=b"\x22" * 32,
        signature=b"\x33" * 64,
    )

    chunk = EncryptedChunk(
        object_id=object_id,
        chunk_id=chunk_id,
        algorithm="AES-256-GCM",
        key_id="test-key",
        nonce=b"0123456789ab",
        ciphertext=b"encrypted-test-payload",
        plaintext_size=16,
        plaintext_sha256="a" * 64,
    )

    pending = PendingVersion(
        version=version,
        delta=delta,
        storage_submission=submission,
        admitted_at=1_700_000_000_100,
    )

    db = FakeMetadataDB()
    root_verifier = Mock()
    root_verifier.verify.return_value = True
    availability_checker = Mock()
    availability_checker.check.return_value = True
    staging_service = Mock()
    pending_chunk_registry = Mock()
    pending_version_repository = FakePendingVersionRepository(pending)
    lock_manager = ObjectLockManager()
    generation_manager = Mock()

    service = EncryptedChunkIngestionService(
        db=db,
        root_verifier=root_verifier,
        availability_checker=availability_checker,
        staging_service=staging_service,
        pending_chunk_registry=pending_chunk_registry,
        pending_version_repository=pending_version_repository,
        lock_manager=lock_manager,
        generation_manager=generation_manager,
    )

    return {
        "service": service,
        "db": db,
        "root_verifier": root_verifier,
        "availability": availability_checker,
        "staging": staging_service,
        "registry": pending_chunk_registry,
        "pending_repo": pending_version_repository,
        "generation": generation_manager,
        "delta": delta,
        "submission": submission,
        "chunk": chunk,
        "pending": pending,
    }


def ingest(setup):
    return setup["service"].ingest(
        setup["delta"],
        (setup["chunk"],),
        setup["submission"],
    )


def test_ingest_successfully_stages_registers_and_forwards(ingestion_setup):
    setup = ingestion_setup

    result = ingest(setup)

    assert result.version_id == setup["delta"].version_id
    assert result.submitted_chunk_ids == frozenset({setup["chunk"].chunk_id})
    assert result.accepted_chunk_count == 1
    assert result.ciphertext_verified is True
    assert result.availability_satisfied is True
    assert result.forwarded_to_generation is True

    assert setup["pending_repo"].pending.ciphertext_status is CiphertextStatus.VERIFIED
    assert (
        setup["pending_repo"].pending.storage_status
        is PendingStorageStatus.IN_PROGRESS
    )
    assert setup["pending_repo"].pending.commit_status is PendingCommitStatus.PENDING

    setup["staging"].stage.assert_called_once_with(
        setup["delta"],
        setup["submission"],
        (setup["chunk"],),
    )
    setup["registry"].register_submission.assert_called_once_with(
        object_id=setup["delta"].object_id,
        source_version_id=setup["delta"].version_id,
        chunk_ids=frozenset({setup["chunk"].chunk_id}),
    )
    setup["availability"].check.assert_called_once_with(
        setup["delta"],
        frozenset({setup["chunk"].chunk_id}),
    )
    setup["generation"].accept_verified_chunks.assert_called_once_with(
        (setup["chunk"],)
    )
    assert all(batch.committed for batch in setup["db"].batches)


def test_rejects_when_pending_version_does_not_exist(ingestion_setup):
    setup = ingestion_setup
    setup["pending_repo"].pending = None

    with pytest.raises(PendingVersionNotAdmissibleError):
        ingest(setup)

    setup["root_verifier"].verify.assert_not_called()
    setup["staging"].stage.assert_not_called()


def test_rejects_delta_or_submission_that_differs_from_admitted_candidate(
    ingestion_setup,
):
    setup = ingestion_setup
    altered_delta = replace(
        setup["delta"],
        created_at=setup["delta"].created_at + 1,
    )

    with pytest.raises(PendingSubmissionMismatchError):
        setup["service"].ingest(
            altered_delta,
            (setup["chunk"],),
            setup["submission"],
        )

    setup["root_verifier"].verify.assert_not_called()
    setup["staging"].stage.assert_not_called()


def test_rejects_non_pending_commit_status(ingestion_setup):
    setup = ingestion_setup
    setup["pending_repo"].pending = replace(
        setup["pending"],
        commit_status=PendingCommitStatus.CANCELLED,
    )

    with pytest.raises(PendingVersionNotAdmissibleError):
        ingest(setup)

    setup["root_verifier"].verify.assert_not_called()


def test_rejects_invalid_ciphertext_status(ingestion_setup):
    setup = ingestion_setup
    setup["pending_repo"].pending = replace(
        setup["pending"],
        ciphertext_status=CiphertextStatus.INVALID,
    )

    with pytest.raises(PendingVersionNotAdmissibleError):
        ingest(setup)

    setup["root_verifier"].verify.assert_not_called()


def test_rejects_unrecoverable_storage_status(ingestion_setup):
    setup = ingestion_setup
    setup["pending_repo"].pending = replace(
        setup["pending"],
        ciphertext_status=CiphertextStatus.VERIFIED,
        storage_status=PendingStorageStatus.UNRECOVERABLE,
    )

    with pytest.raises(PendingVersionNotAdmissibleError):
        ingest(setup)

    setup["root_verifier"].verify.assert_not_called()


def test_invalid_root_marks_ciphertext_invalid_and_stops_pipeline(ingestion_setup):
    setup = ingestion_setup
    setup["root_verifier"].verify.return_value = False

    with pytest.raises(InvalidEncryptedChunkSubmissionError):
        ingest(setup)

    assert setup["pending_repo"].pending.ciphertext_status is CiphertextStatus.INVALID
    assert setup["pending_repo"].pending.storage_status is PendingStorageStatus.NOT_STARTED
    assert setup["pending_repo"].updates == [
        {"ciphertext_status": CiphertextStatus.RECEIVING},
        {"ciphertext_status": CiphertextStatus.INVALID},
    ]
    setup["staging"].stage.assert_not_called()
    setup["registry"].register_submission.assert_not_called()
    setup["generation"].accept_verified_chunks.assert_not_called()


def test_root_verifier_operational_exception_leaves_receiving(ingestion_setup):
    setup = ingestion_setup
    setup["root_verifier"].verify.side_effect = RuntimeError("verifier unavailable")

    with pytest.raises(RuntimeError, match="verifier unavailable"):
        ingest(setup)

    assert setup["pending_repo"].pending.ciphertext_status is CiphertextStatus.RECEIVING
    setup["staging"].stage.assert_not_called()
    setup["registry"].register_submission.assert_not_called()


def test_staging_failure_leaves_ciphertext_receiving(ingestion_setup):
    setup = ingestion_setup
    setup["staging"].stage.side_effect = OSError("disk unavailable")

    with pytest.raises(OSError, match="disk unavailable"):
        ingest(setup)

    assert setup["pending_repo"].pending.ciphertext_status is CiphertextStatus.RECEIVING
    setup["registry"].register_submission.assert_not_called()
    setup["generation"].accept_verified_chunks.assert_not_called()


def test_registry_failure_leaves_ciphertext_verified_and_does_not_forward(
    ingestion_setup,
):
    setup = ingestion_setup
    setup["registry"].register_submission.side_effect = RuntimeError("metadata unavailable")

    with pytest.raises(RuntimeError, match="metadata unavailable"):
        ingest(setup)

    assert setup["pending_repo"].pending.ciphertext_status is CiphertextStatus.VERIFIED
    setup["generation"].accept_verified_chunks.assert_not_called()


def test_unavailable_chunk_keeps_verified_staging_without_generation_forward(
    ingestion_setup,
):
    setup = ingestion_setup
    setup["availability"].check.return_value = False

    with pytest.raises(ChunkAvailabilityError):
        ingest(setup)

    assert setup["pending_repo"].pending.ciphertext_status is CiphertextStatus.VERIFIED
    assert setup["pending_repo"].pending.storage_status is PendingStorageStatus.NOT_STARTED
    setup["registry"].register_submission.assert_called_once()
    setup["generation"].accept_verified_chunks.assert_not_called()


def test_generation_failure_keeps_storage_in_progress_for_retry(ingestion_setup):
    setup = ingestion_setup
    setup["generation"].accept_verified_chunks.side_effect = RuntimeError(
        "generation temporarily unavailable"
    )

    with pytest.raises(GenerationIngestionError) as exc_info:
        ingest(setup)

    assert isinstance(exc_info.value.__cause__, RuntimeError)
    assert setup["pending_repo"].pending.ciphertext_status is CiphertextStatus.VERIFIED
    assert setup["pending_repo"].pending.storage_status is PendingStorageStatus.IN_PROGRESS


def test_retry_of_verified_in_progress_submission_forwards_again(ingestion_setup):
    setup = ingestion_setup
    setup["pending_repo"].pending = replace(
        setup["pending"],
        ciphertext_status=CiphertextStatus.VERIFIED,
        storage_status=PendingStorageStatus.IN_PROGRESS,
    )

    result = ingest(setup)

    assert result.forwarded_to_generation is True
    assert result.accepted_chunk_count == 1
    assert setup["pending_repo"].updates == []
    setup["root_verifier"].verify.assert_called_once()
    setup["staging"].stage.assert_called_once()
    setup["registry"].register_submission.assert_called_once()
    setup["generation"].accept_verified_chunks.assert_called_once()


def test_ready_submission_is_not_forwarded_again(ingestion_setup):
    setup = ingestion_setup
    setup["pending_repo"].pending = replace(
        setup["pending"],
        ciphertext_status=CiphertextStatus.VERIFIED,
        storage_status=PendingStorageStatus.READY,
    )

    result = ingest(setup)

    assert result.ciphertext_verified is True
    assert result.availability_satisfied is True
    assert result.forwarded_to_generation is False
    assert result.accepted_chunk_count == 0
    setup["generation"].accept_verified_chunks.assert_not_called()


def test_does_not_downgrade_verified_ciphertext_on_retry(ingestion_setup):
    setup = ingestion_setup
    setup["pending_repo"].pending = replace(
        setup["pending"],
        ciphertext_status=CiphertextStatus.VERIFIED,
    )

    ingest(setup)

    assert setup["pending_repo"].updates == [
        {"storage_status": PendingStorageStatus.IN_PROGRESS}
    ]
    assert setup["pending_repo"].pending.ciphertext_status is CiphertextStatus.VERIFIED


@pytest.mark.parametrize(
    "dependency_name",
    [
        "db",
        "root_verifier",
        "availability_checker",
        "staging_service",
        "pending_chunk_registry",
        "pending_version_repository",
        "lock_manager",
        "generation_manager",
    ],
)
def test_constructor_rejects_missing_dependency(ingestion_setup, dependency_name):
    setup = ingestion_setup
    kwargs = {
        "db": setup["db"],
        "root_verifier": setup["root_verifier"],
        "availability_checker": setup["availability"],
        "staging_service": setup["staging"],
        "pending_chunk_registry": setup["registry"],
        "pending_version_repository": setup["pending_repo"],
        "lock_manager": ObjectLockManager(),
        "generation_manager": setup["generation"],
    }
    kwargs[dependency_name] = None

    with pytest.raises(TypeError, match=f"{dependency_name} is required"):
        EncryptedChunkIngestionService(**kwargs)
