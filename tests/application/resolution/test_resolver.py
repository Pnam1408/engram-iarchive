from __future__ import annotations

import hashlib
from types import SimpleNamespace
from uuid import uuid4

import pytest

from engram.application.models import StorageSubmission
from engram.application.staging import SubmissionStagingService
from engram.application.resolution.pending_chunk_source_resolver import (
    PendingChunkSourceResolver,
)
from engram.infrastructure.staging.local_submission_staging_store import (
    LocalSubmissionStagingStore,
)
from engram.metadata.logical.models import ChunkRef, VersionDelta
from engram.processing.artifacts import EncryptedChunk


class FakePendingChunkRegistry:
    """Minimal registry fake for resolver tests."""

    def __init__(self, sources=()):
        self._sources = tuple(sources)

    def find_sources(
        self,
        object_id: str,
        chunk_id: str,
    ) -> tuple:
        return tuple(
            source
            for source in self._sources
            if source.object_id == object_id and source.chunk_id == chunk_id
        )


def make_source(
    object_id: str,
    chunk_id: str,
    version_id: str,
):
    return SimpleNamespace(
        object_id=object_id,
        chunk_id=chunk_id,
        source_version_id=version_id,
    )


def make_chunk(
    object_id: str,
    chunk_id: str,
    ciphertext: bytes = b"encrypted-sample-data",
) -> EncryptedChunk:
    plaintext = b"sample plaintext"

    return EncryptedChunk(
        object_id=object_id,
        chunk_id=chunk_id,
        algorithm="AES-256-GCM",
        key_id="test-key",
        nonce=b"0123456789ab",
        ciphertext=ciphertext,
        plaintext_size=len(plaintext),
        plaintext_sha256=hashlib.sha256(plaintext).hexdigest(),
    )


@pytest.fixture
def staged_submission(tmp_path):
    object_id = "test-object"
    version_id = str(uuid4())
    chunk_id = str(uuid4())

    chunk = make_chunk(object_id, chunk_id)

    delta = VersionDelta(
        object_id=object_id,
        version_id=version_id,
        sequence=1,
        added_chunks=(
            ChunkRef(
                chunk_ref_id=str(uuid4()),
                chunk_id=chunk_id,
                order_key="a0",
            ),
        ),
        removed_chunk_ref_ids=(),
        created_at=1_700_000_000_000,
    )

    submission = StorageSubmission(
        version_id=version_id,
        encrypted_chunk_root=b"\x01" * 32,
        signature=b"\x02" * 64,
    )

    store = LocalSubmissionStagingStore(tmp_path / "staging")

    staging_service = SubmissionStagingService(
        store,
        clock=lambda: 1_700_000_000_000,
    )

    staging_service.stage(
        delta,
        submission,
        (chunk,),
    )

    return SimpleNamespace(
        store=store,
        staging_service=staging_service,
        object_id=object_id,
        version_id=version_id,
        chunk_id=chunk_id,
    )


def make_resolver(staged_submission, sources=()):
    registry = FakePendingChunkRegistry(sources)

    return PendingChunkSourceResolver(
        registry,
        staged_submission.staging_service,
    )


def test_resolves_valid_staged_chunk(staged_submission):
    source = make_source(
        staged_submission.object_id,
        staged_submission.chunk_id,
        staged_submission.version_id,
    )

    resolver = make_resolver(staged_submission, (source,))

    assert resolver.is_available(
        staged_submission.object_id,
        staged_submission.chunk_id,
    )


def test_returns_false_when_no_source_is_registered(staged_submission):
    resolver = make_resolver(staged_submission)

    assert not resolver.is_available(
        staged_submission.object_id,
        staged_submission.chunk_id,
    )


def test_returns_false_when_registered_submission_does_not_exist(
    staged_submission,
):
    missing_version_id = str(uuid4())

    source = make_source(
        staged_submission.object_id,
        staged_submission.chunk_id,
        missing_version_id,
    )

    resolver = make_resolver(staged_submission, (source,))

    assert not resolver.is_available(
        staged_submission.object_id,
        staged_submission.chunk_id,
    )


def test_returns_false_when_chunk_is_not_in_staged_submission(
    staged_submission,
):
    missing_chunk_id = str(uuid4())

    source = make_source(
        staged_submission.object_id,
        missing_chunk_id,
        staged_submission.version_id,
    )

    resolver = make_resolver(staged_submission, (source,))

    assert not resolver.is_available(
        staged_submission.object_id,
        missing_chunk_id,
    )


def test_raises_integrity_error_when_staged_record_is_missing(
    staged_submission,
):
    from engram.application.staging.submission_staging_service import (
        StagingIntegrityError,
    )

    submission_path = staged_submission.store._submission_path(
        staged_submission.object_id,
        staged_submission.version_id,
    )

    record_path = (
        submission_path
        / staged_submission.store.RECORDS_DIRECTORY
        / staged_submission.store._record_filename(staged_submission.chunk_id)
    )

    record_path.unlink()

    source = make_source(
        staged_submission.object_id,
        staged_submission.chunk_id,
        staged_submission.version_id,
    )

    resolver = make_resolver(staged_submission, (source,))

    with pytest.raises(StagingIntegrityError):
        resolver.is_available(
            staged_submission.object_id,
            staged_submission.chunk_id,
        )


def test_raises_integrity_error_when_staged_record_is_corrupted(
    staged_submission,
):
    from engram.application.staging.submission_staging_service import (
        StagingIntegrityError,
    )

    submission_path = staged_submission.store._submission_path(
        staged_submission.object_id,
        staged_submission.version_id,
    )

    record_path = (
        submission_path
        / staged_submission.store.RECORDS_DIRECTORY
        / staged_submission.store._record_filename(staged_submission.chunk_id)
    )

    record_path.write_bytes(b"corrupted-record")

    source = make_source(
        staged_submission.object_id,
        staged_submission.chunk_id,
        staged_submission.version_id,
    )

    resolver = make_resolver(staged_submission, (source,))

    with pytest.raises(StagingIntegrityError):
        resolver.is_available(
            staged_submission.object_id,
            staged_submission.chunk_id,
        )
