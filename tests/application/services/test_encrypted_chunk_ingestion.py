from __future__ import annotations

import hashlib
import uuid
from contextlib import nullcontext
from dataclasses import replace

import pytest

from engram.application.models import (
    CiphertextStatus,
    PendingStorageStatus,
    PendingVersion,
)
from engram.contract import StorageSubmission
from engram.application.services.encrypted_chunk_ingestion import (
    EncryptedChunkIngestionService,
    GenerationIngestionError,
)
from engram.metadata.logical.models import ChunkRef, Version, VersionDelta
from engram.processing.artifacts import EncryptedChunk


def uid() -> str:
    return str(uuid.uuid4())


class FakeBatch:
    def __init__(self):
        self.committed = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def commit(self):
        self.committed = True


class FakeDB:
    def batch(self):
        return FakeBatch()


class FakePendingVersionRepository:
    def __init__(self, pending):
        self.pending = pending

    def get(self, object_id, sequence):
        if (
            self.pending.version.object_id == object_id
            and self.pending.version.sequence == sequence
        ):
            return self.pending
        return None

    def update_status(
        self,
        object_id,
        sequence,
        *,
        ciphertext_status=None,
        storage_status=None,
        batch,
    ):
        changes = {}
        if ciphertext_status is not None:
            changes["ciphertext_status"] = ciphertext_status
        if storage_status is not None:
            changes["storage_status"] = storage_status
        self.pending = replace(self.pending, **changes)
        return self.pending


class FakeRootVerifier:
    def verify(self, delta, chunks, submission):
        return True


class FakeAvailabilityChecker:
    def check(self, delta, submitted_chunk_ids):
        return True


class FakeStagingService:
    def __init__(self):
        self.calls = []

    def stage(self, delta, submission, chunks):
        self.calls.append((delta, submission, chunks))


class FakePendingChunkRegistry:
    def __init__(self):
        self.calls = []

    def register_submission(self, *, object_id, source_version_id, chunk_ids):
        self.calls.append((object_id, source_version_id, chunk_ids))


class FakeLockManager:
    def lock_for(self, object_id):
        return nullcontext()


class FakeGenerationCoordinator:
    def __init__(self, *, error=None):
        self.error = error
        self.calls = []
        self.result = object()

    def accept_submission(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return self.result


def build_inputs(*, chunks=None, storage_status=PendingStorageStatus.NOT_STARTED):
    object_id = "object-test"
    version_id = uid()
    chunk_id = uid()
    if chunks is None:
        chunks = (
            EncryptedChunk(
                object_id=object_id,
                chunk_id=chunk_id,
                algorithm="AES-256-GCM",
                key_id="test-key",
                nonce=b"0123456789ab",
                ciphertext=b"encrypted-payload",
                plaintext_size=16,
                plaintext_sha256=hashlib.sha256(b"plaintext").hexdigest(),
            ),
        )
    refs = tuple(
        ChunkRef(chunk_ref_id=uid(), chunk_id=chunk.chunk_id, order_key=f"a{i}")
        for i, chunk in enumerate(chunks)
    )
    delta = VersionDelta(
        object_id=object_id,
        version_id=version_id,
        sequence=1,
        added_chunks=refs,
        removed_chunk_ref_ids=(),
        created_at=100,
    )
    version = Version(
        version_id=version_id,
        object_id=object_id,
        sequence=1,
        parent_version_id=None,
        delta_root=b"d" * 32,
        previous_version_hash=None,
        codec="ENGRAM-V1",
        writer_public_key=b"writer-public-key",
        signature=b"version-signature",
        created_at=100,
    )
    submission = StorageSubmission(
        version_id=version_id,
        encrypted_chunk_root=b"r" * 32,
        signature=b"s" * 64,
    )
    pending = PendingVersion(
        version=version,
        delta=delta,
        storage_submission=submission,
        admitted_at=100,
        storage_status=storage_status,
    )
    return delta, submission, tuple(chunks), pending


def build_service(pending, generation_coordinator):
    staging = FakeStagingService()
    registry = FakePendingChunkRegistry()
    pending_repository = FakePendingVersionRepository(pending)
    service = EncryptedChunkIngestionService(
        db=FakeDB(),
        root_verifier=FakeRootVerifier(),
        availability_checker=FakeAvailabilityChecker(),
        staging_service=staging,
        pending_chunk_registry=registry,
        pending_version_repository=pending_repository,
        lock_manager=FakeLockManager(),
        generation_manager=generation_coordinator,
    )
    return service, pending_repository, staging, registry


def test_ingestion_forwards_submission_identity_and_fingerprint():
    delta, submission, chunks, pending = build_inputs()
    coordinator = FakeGenerationCoordinator()
    service, pending_repository, staging, registry = build_service(pending, coordinator)

    result = service.ingest(delta, chunks, submission)

    assert len(coordinator.calls) == 1
    call = coordinator.calls[0]
    assert call["object_id"] == delta.object_id
    assert call["version_id"] == delta.version_id
    assert len(call["fingerprint"]) == 32
    assert call["chunks"] == chunks
    assert result.generation_outcome is coordinator.result
    assert result.forwarded_to_generation is True
    assert result.accepted_chunk_count == len(chunks)
    assert pending_repository.pending.ciphertext_status is CiphertextStatus.VERIFIED
    assert pending_repository.pending.storage_status is PendingStorageStatus.IN_PROGRESS
    assert len(staging.calls) == 1
    assert len(registry.calls) == 1


def test_submission_fingerprint_is_independent_of_chunk_upload_order():
    delta, submission, chunks, _ = build_inputs()
    reversed_chunks = tuple(reversed(chunks))

    first = EncryptedChunkIngestionService._submission_fingerprint(
        delta, submission, chunks
    )
    second = EncryptedChunkIngestionService._submission_fingerprint(
        delta, submission, reversed_chunks
    )

    assert first == second
    assert len(first) == 32


def test_empty_submission_still_gets_ingestion_receipt_but_is_not_forwarded():
    delta, submission, _, pending = build_inputs(chunks=())
    coordinator = FakeGenerationCoordinator()
    service, _, _, _ = build_service(pending, coordinator)

    result = service.ingest(delta, (), submission)

    assert len(coordinator.calls) == 1
    assert coordinator.calls[0]["chunks"] == ()
    assert result.accepted_chunk_count == 0
    assert result.forwarded_to_generation is False


def test_generation_failure_is_wrapped_and_storage_remains_in_progress():
    delta, submission, chunks, pending = build_inputs()
    coordinator = FakeGenerationCoordinator(error=RuntimeError("buffer failure"))
    service, pending_repository, _, _ = build_service(pending, coordinator)

    with pytest.raises(GenerationIngestionError):
        service.ingest(delta, chunks, submission)

    assert pending_repository.pending.storage_status is PendingStorageStatus.IN_PROGRESS


def test_ready_version_does_not_call_generation_coordinator():
    delta, submission, chunks, pending = build_inputs(
        storage_status=PendingStorageStatus.READY
    )
    coordinator = FakeGenerationCoordinator()
    service, _, _, _ = build_service(pending, coordinator)

    result = service.ingest(delta, chunks, submission)

    assert coordinator.calls == []
    assert result.forwarded_to_generation is False
    assert result.accepted_chunk_count == 0
