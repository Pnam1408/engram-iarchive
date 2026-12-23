from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path

import pytest

from engram.application.models import StorageSubmission
from engram.application.staging import (
    InvalidStagingSubmissionError,
    StagingConflictError,
    StagingIntegrityError,
    SubmissionStagingService,
)
from engram.infrastructure.staging import LocalSubmissionStagingStore
from engram.metadata.logical.models import ChunkRef, VersionDelta
from engram.processing.artifacts import EncryptedChunk
from engram.processing.payload.format import encode_record

# ----------------------------------------------------------------------
# Fixtures and helpers
# ----------------------------------------------------------------------


OBJECT_ID = "test-object-001"
FIXED_TIME = 1_800_000_000_000


def new_uuid() -> str:
    return str(uuid.uuid4())


def make_chunk(
    *,
    object_id: str = OBJECT_ID,
    chunk_id: str | None = None,
    ciphertext: bytes = b"encrypted-payload",
) -> EncryptedChunk:
    return EncryptedChunk(
        object_id=object_id,
        chunk_id=chunk_id or new_uuid(),
        algorithm="AES-256-GCM",
        key_id="test-key-001",
        nonce=b"0123456789ab",
        ciphertext=ciphertext,
        plaintext_size=100,
        plaintext_sha256=hashlib.sha256(b"plaintext").hexdigest(),
        aad_version=2,
    )


def make_chunk_ref(
    chunk_id: str,
    *,
    order_key: str = "a0",
) -> ChunkRef:
    return ChunkRef(
        chunk_ref_id=new_uuid(),
        chunk_id=chunk_id,
        order_key=order_key,
    )


def make_delta(
    chunk_ids: tuple[str, ...],
    *,
    object_id: str = OBJECT_ID,
    version_id: str | None = None,
) -> VersionDelta:
    return VersionDelta(
        object_id=object_id,
        version_id=version_id or new_uuid(),
        sequence=1,
        added_chunks=tuple(
            make_chunk_ref(chunk_id, order_key=f"a{i}")
            for i, chunk_id in enumerate(chunk_ids)
        ),
        removed_chunk_ref_ids=(),
        created_at=FIXED_TIME,
    )


def make_submission(
    version_id: str,
    *,
    root: bytes = b"\x11" * 32,
) -> StorageSubmission:
    return StorageSubmission(
        version_id=version_id,
        encrypted_chunk_root=root,
        signature=b"\x22" * 64,
    )


@pytest.fixture
def store(tmp_path: Path) -> LocalSubmissionStagingStore:
    return LocalSubmissionStagingStore(tmp_path / "submission-staging")


@pytest.fixture
def service(
    store: LocalSubmissionStagingStore,
) -> SubmissionStagingService:
    return SubmissionStagingService(
        store,
        clock=lambda: FIXED_TIME,
    )


@pytest.fixture
def sample_submission():
    chunks = (
        make_chunk(),
        make_chunk(),
    )
    delta = make_delta(tuple(chunk.chunk_id for chunk in chunks))
    submission = make_submission(delta.version_id)

    return delta, submission, chunks


# ----------------------------------------------------------------------
# Successful staging
# ----------------------------------------------------------------------


def test_stage_stores_all_uploaded_chunks(
    service: SubmissionStagingService,
    store: LocalSubmissionStagingStore,
    sample_submission,
) -> None:
    delta, submission, chunks = sample_submission

    staged = service.stage(delta, submission, chunks)

    assert staged.object_id == delta.object_id
    assert staged.version_id == delta.version_id
    assert staged.encrypted_chunk_root == submission.encrypted_chunk_root
    assert staged.completed_at == FIXED_TIME

    assert len(staged.records) == len(chunks)

    for chunk in chunks:
        record = next(
            item for item in staged.records if item.chunk_id == chunk.chunk_id
        )

        encoded = encode_record(chunk)

        assert record.record_hash == hashlib.sha256(encoded).digest()
        assert record.record_length == len(encoded)

        assert (
            store.read_record(
                delta.object_id,
                delta.version_id,
                chunk.chunk_id,
            )
            == encoded
        )

    assert store.exists(delta.object_id, delta.version_id)


def test_stage_calculates_total_bytes(
    service: SubmissionStagingService,
    sample_submission,
) -> None:
    delta, submission, chunks = sample_submission

    staged = service.stage(delta, submission, chunks)

    expected_total = sum(len(encode_record(chunk)) for chunk in chunks)

    assert staged.total_bytes == expected_total
    assert staged.total_bytes == sum(record.record_length for record in staged.records)


def test_stage_records_are_sorted_by_chunk_id(
    service: SubmissionStagingService,
    sample_submission,
) -> None:
    delta, submission, chunks = sample_submission

    staged = service.stage(delta, submission, chunks)

    actual_ids = [record.chunk_id for record in staged.records]

    assert actual_ids == sorted(actual_ids)


def test_stage_writes_complete_manifest(
    service: SubmissionStagingService,
    store: LocalSubmissionStagingStore,
    sample_submission,
) -> None:
    delta, submission, chunks = sample_submission

    staged = service.stage(delta, submission, chunks)

    manifest_bytes = store.read_manifest(
        delta.object_id,
        delta.version_id,
    )
    manifest = json.loads(manifest_bytes)

    assert manifest["format_version"] == 1
    assert manifest["status"] == "COMPLETE"
    assert manifest["object_id"] == delta.object_id
    assert manifest["version_id"] == delta.version_id
    assert manifest["encrypted_chunk_root"] == (submission.encrypted_chunk_root.hex())
    assert manifest["record_count"] == len(chunks)
    assert manifest["total_bytes"] == staged.total_bytes
    assert manifest["completed_at"] == FIXED_TIME


def test_stage_manifest_uses_deterministic_json_encoding(
    service: SubmissionStagingService,
    store: LocalSubmissionStagingStore,
    sample_submission,
) -> None:
    delta, submission, chunks = sample_submission

    service.stage(delta, submission, chunks)

    manifest_bytes = store.read_manifest(
        delta.object_id,
        delta.version_id,
    )

    manifest = json.loads(manifest_bytes)

    expected = json.dumps(
        manifest,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")

    assert manifest_bytes == expected


# ----------------------------------------------------------------------
# Empty submission
# ----------------------------------------------------------------------


def test_stage_accepts_empty_submission(
    service: SubmissionStagingService,
    store: LocalSubmissionStagingStore,
) -> None:
    delta = make_delta(())
    submission = make_submission(delta.version_id)

    staged = service.stage(delta, submission, ())

    assert staged.records == ()
    assert staged.total_bytes == 0
    assert staged.completed_at == FIXED_TIME

    assert store.exists(delta.object_id, delta.version_id)

    manifest = json.loads(store.read_manifest(delta.object_id, delta.version_id))

    assert manifest["record_count"] == 0
    assert manifest["total_bytes"] == 0
    assert manifest["records"] == []


# ----------------------------------------------------------------------
# Delta and submission relationship
# ----------------------------------------------------------------------


def test_stage_accepts_uploaded_chunks_as_subset_of_delta(
    service: SubmissionStagingService,
) -> None:
    uploaded_chunk = make_chunk()
    reused_chunk_id = new_uuid()

    delta = make_delta((uploaded_chunk.chunk_id, reused_chunk_id))
    submission = make_submission(delta.version_id)

    staged = service.stage(
        delta,
        submission,
        (uploaded_chunk,),
    )

    assert len(staged.records) == 1
    assert staged.records[0].chunk_id == uploaded_chunk.chunk_id


def test_stage_rejects_chunk_not_referenced_by_delta(
    service: SubmissionStagingService,
) -> None:
    referenced_chunk = make_chunk()
    unrelated_chunk = make_chunk()

    delta = make_delta((referenced_chunk.chunk_id,))
    submission = make_submission(delta.version_id)

    with pytest.raises(InvalidStagingSubmissionError):
        service.stage(
            delta,
            submission,
            (unrelated_chunk,),
        )


def test_stage_rejects_chunk_from_another_object(
    service: SubmissionStagingService,
) -> None:
    chunk = make_chunk(object_id="another-object")

    delta = make_delta((chunk.chunk_id,))
    submission = make_submission(delta.version_id)

    with pytest.raises(InvalidStagingSubmissionError):
        service.stage(delta, submission, (chunk,))


def test_stage_rejects_duplicate_uploaded_chunk_ids(
    service: SubmissionStagingService,
) -> None:
    chunk = make_chunk()

    delta = make_delta((chunk.chunk_id,))
    submission = make_submission(delta.version_id)

    duplicate = make_chunk(
        chunk_id=chunk.chunk_id,
        ciphertext=b"different-ciphertext",
    )

    with pytest.raises(InvalidStagingSubmissionError):
        service.stage(
            delta,
            submission,
            (chunk, duplicate),
        )


def test_stage_rejects_submission_with_wrong_version_id(
    service: SubmissionStagingService,
) -> None:
    chunk = make_chunk()
    delta = make_delta((chunk.chunk_id,))

    submission = make_submission(new_uuid())

    with pytest.raises(InvalidStagingSubmissionError):
        service.stage(delta, submission, (chunk,))


def test_stage_rejects_non_tuple_chunks(
    service: SubmissionStagingService,
) -> None:
    chunk = make_chunk()
    delta = make_delta((chunk.chunk_id,))
    submission = make_submission(delta.version_id)

    with pytest.raises(TypeError):
        service.stage(
            delta,
            submission,
            [chunk],  # type: ignore[arg-type]
        )


def test_stage_rejects_non_encrypted_chunk(
    service: SubmissionStagingService,
) -> None:
    chunk = make_chunk()
    delta = make_delta((chunk.chunk_id,))
    submission = make_submission(delta.version_id)

    with pytest.raises(TypeError):
        service.stage(
            delta,
            submission,
            (object(),),  # type: ignore[arg-type]
        )


# ----------------------------------------------------------------------
# Idempotency
# ----------------------------------------------------------------------


def test_stage_is_idempotent_for_same_submission(
    service: SubmissionStagingService,
    store: LocalSubmissionStagingStore,
    sample_submission,
) -> None:
    delta, submission, chunks = sample_submission

    first = service.stage(delta, submission, chunks)
    second = service.stage(delta, submission, chunks)

    assert first == second

    assert store.exists(delta.object_id, delta.version_id)


def test_stage_idempotency_does_not_change_completed_at(
    service: SubmissionStagingService,
    sample_submission,
) -> None:
    delta, submission, chunks = sample_submission

    first = service.stage(delta, submission, chunks)
    second = service.stage(delta, submission, chunks)

    assert first.completed_at == second.completed_at


def test_stage_rejects_existing_submission_with_different_root(
    service: SubmissionStagingService,
    sample_submission,
) -> None:
    delta, submission, chunks = sample_submission

    service.stage(delta, submission, chunks)

    different_submission = make_submission(
        delta.version_id,
        root=b"\x33" * 32,
    )

    with pytest.raises(StagingConflictError):
        service.stage(delta, different_submission, chunks)


def test_stage_rejects_existing_submission_with_different_records(
    service: SubmissionStagingService,
    sample_submission,
) -> None:
    delta, submission, chunks = sample_submission

    service.stage(delta, submission, chunks)

    modified_chunks = (
        make_chunk(
            chunk_id=chunks[0].chunk_id,
            ciphertext=b"modified-ciphertext",
        ),
        chunks[1],
    )

    with pytest.raises(StagingConflictError):
        service.stage(delta, submission, modified_chunks)


def test_stage_rejects_existing_submission_with_different_chunk_set(
    service: SubmissionStagingService,
    sample_submission,
) -> None:
    delta, submission, chunks = sample_submission

    service.stage(delta, submission, chunks)

    with pytest.raises(StagingConflictError):
        service.stage(delta, submission, (chunks[0],))


# ----------------------------------------------------------------------
# Existing staging integrity
# ----------------------------------------------------------------------


def test_stage_detects_modified_persisted_record(
    service: SubmissionStagingService,
    store: LocalSubmissionStagingStore,
    sample_submission,
) -> None:
    delta, submission, chunks = sample_submission

    service.stage(delta, submission, chunks)

    submission_path = store._submission_path(
        delta.object_id,
        delta.version_id,
    )

    record = next(
        item
        for item in json.loads(store.read_manifest(delta.object_id, delta.version_id))[
            "records"
        ]
        if item["chunk_id"] == chunks[0].chunk_id
    )

    record_path = submission_path / record["record_file"]
    record_path.write_bytes(b"tampered-record")

    with pytest.raises(StagingIntegrityError):
        service.stage(delta, submission, chunks)


def test_stage_detects_missing_persisted_record(
    service: SubmissionStagingService,
    store: LocalSubmissionStagingStore,
    sample_submission,
) -> None:
    delta, submission, chunks = sample_submission

    service.stage(delta, submission, chunks)

    submission_path = store._submission_path(
        delta.object_id,
        delta.version_id,
    )

    record = next(
        item
        for item in json.loads(store.read_manifest(delta.object_id, delta.version_id))[
            "records"
        ]
        if item["chunk_id"] == chunks[0].chunk_id
    )

    (submission_path / record["record_file"]).unlink()

    with pytest.raises(StagingIntegrityError):
        service.stage(delta, submission, chunks)


def test_stage_detects_malformed_manifest(
    service: SubmissionStagingService,
    store: LocalSubmissionStagingStore,
    sample_submission,
) -> None:
    delta, submission, chunks = sample_submission

    service.stage(delta, submission, chunks)

    submission_path = store._submission_path(
        delta.object_id,
        delta.version_id,
    )

    (submission_path / "manifest.json").write_bytes(b"{invalid-json")

    with pytest.raises(StagingIntegrityError):
        service.stage(delta, submission, chunks)


def test_stage_detects_wrong_manifest_record_count(
    service: SubmissionStagingService,
    store: LocalSubmissionStagingStore,
    sample_submission,
) -> None:
    delta, submission, chunks = sample_submission

    service.stage(delta, submission, chunks)

    manifest_path = (
        store._submission_path(delta.object_id, delta.version_id) / "manifest.json"
    )

    manifest = json.loads(manifest_path.read_bytes())
    manifest["record_count"] += 1
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(StagingIntegrityError):
        service.stage(delta, submission, chunks)


def test_stage_detects_wrong_manifest_object_id(
    service: SubmissionStagingService,
    store: LocalSubmissionStagingStore,
    sample_submission,
) -> None:
    delta, submission, chunks = sample_submission

    service.stage(delta, submission, chunks)

    manifest_path = (
        store._submission_path(delta.object_id, delta.version_id) / "manifest.json"
    )

    manifest = json.loads(manifest_path.read_bytes())
    manifest["object_id"] = "another-object"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(StagingIntegrityError):
        service.stage(delta, submission, chunks)


def test_stage_detects_manifest_with_non_complete_status(
    service: SubmissionStagingService,
    store: LocalSubmissionStagingStore,
    sample_submission,
) -> None:
    delta, submission, chunks = sample_submission

    service.stage(delta, submission, chunks)

    manifest_path = (
        store._submission_path(delta.object_id, delta.version_id) / "manifest.json"
    )

    manifest = json.loads(manifest_path.read_bytes())
    manifest["status"] = "IN_PROGRESS"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(StagingIntegrityError):
        service.stage(delta, submission, chunks)


# ----------------------------------------------------------------------
# Failure handling and temporary cleanup
# ----------------------------------------------------------------------


def test_stage_discards_temporary_area_when_record_write_fails(
    store: LocalSubmissionStagingStore,
    sample_submission,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delta, submission, chunks = sample_submission
    service = SubmissionStagingService(
        store,
        clock=lambda: FIXED_TIME,
    )

    def failing_encode_record(chunk: EncryptedChunk) -> bytes:
        raise RuntimeError("simulated serialization failure")

    monkeypatch.setattr(
        "engram.application.staging.submission_staging_service.encode_record",
        failing_encode_record,
    )

    with pytest.raises(RuntimeError, match="simulated serialization failure"):
        service.stage(delta, submission, chunks)

    temporary_directories = [
        path for path in (store._root / ".tmp").iterdir() if path.is_dir()
    ]

    assert temporary_directories == []
    assert not store.exists(delta.object_id, delta.version_id)


def test_stage_discards_temporary_area_when_store_write_fails(
    store: LocalSubmissionStagingStore,
    sample_submission,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delta, submission, chunks = sample_submission
    service = SubmissionStagingService(
        store,
        clock=lambda: FIXED_TIME,
    )

    def failing_write_record(
        temporary_id: str,
        chunk_id: str,
        data: bytes,
    ) -> str:
        raise OSError("simulated disk failure")

    monkeypatch.setattr(store, "write_record", failing_write_record)

    with pytest.raises(OSError, match="simulated disk failure"):
        service.stage(delta, submission, chunks)

    temporary_directories = [
        path for path in (store._root / ".tmp").iterdir() if path.is_dir()
    ]

    assert temporary_directories == []
    assert not store.exists(delta.object_id, delta.version_id)


def test_stage_discards_temporary_area_when_manifest_write_fails(
    store: LocalSubmissionStagingStore,
    sample_submission,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delta, submission, chunks = sample_submission
    service = SubmissionStagingService(
        store,
        clock=lambda: FIXED_TIME,
    )

    def failing_write_manifest(
        temporary_id: str,
        manifest: bytes,
    ) -> None:
        raise OSError("simulated manifest write failure")

    monkeypatch.setattr(store, "write_manifest", failing_write_manifest)

    with pytest.raises(OSError, match="simulated manifest write failure"):
        service.stage(delta, submission, chunks)

    temporary_directories = [
        path for path in (store._root / ".tmp").iterdir() if path.is_dir()
    ]

    assert temporary_directories == []
    assert not store.exists(delta.object_id, delta.version_id)


# ----------------------------------------------------------------------
# Manifest deserialization
# ----------------------------------------------------------------------


def test_deserialize_manifest_rejects_unsupported_format_version() -> None:
    payload = {
        "format_version": 999,
        "status": "COMPLETE",
        "records": [],
    }

    with pytest.raises(StagingIntegrityError):
        SubmissionStagingService._deserialize_manifest(payload)


def test_deserialize_manifest_rejects_non_object_payload() -> None:
    with pytest.raises(StagingIntegrityError):
        SubmissionStagingService._deserialize_manifest([])


def test_deserialize_manifest_rejects_non_list_records() -> None:
    payload = {
        "format_version": 2,
        "status": "COMPLETE",
        "records": {},
    }

    with pytest.raises(StagingIntegrityError):
        SubmissionStagingService._deserialize_manifest(payload)
