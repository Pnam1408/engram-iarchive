from uuid import UUID

import pytest

from engram.application.ports.models import EncryptedChunkSubmission
from engram.contract import StorageSubmission
from engram.metadata.logical.models import ChunkRef, VersionDelta
from engram.metadata.logical.services import OrderKeyService
from engram.processing.artifacts import EncryptedChunk


def uid(value: int) -> str:
    return str(UUID(int=value, version=4))


def make_delta(chunk_ids: tuple[str, ...]) -> VersionDelta:
    key_service = OrderKeyService()
    keys = key_service.generate_n_between(None, None, len(chunk_ids))
    refs = tuple(
        ChunkRef(
            chunk_ref_id=uid(100 + index),
            chunk_id=chunk_id,
            order_key=keys[index],
        )
        for index, chunk_id in enumerate(chunk_ids)
    )
    return VersionDelta(
        object_id="object-1",
        version_id=uid(1),
        sequence=2,
        added_chunks=refs,
        removed_chunk_ref_ids=(),
        created_at=123,
    )


def make_submission(delta: VersionDelta, chunks=()) -> EncryptedChunkSubmission:
    return EncryptedChunkSubmission(
        delta=delta,
        storage_submission=StorageSubmission(
            version_id=delta.version_id,
            encrypted_chunk_root=b"\x01" * 32,
            signature=b"\x02" * 64,
        ),
        chunks=tuple(chunks),
    )


def make_encrypted_chunk(chunk_id: str, *, object_id="object-1") -> EncryptedChunk:
    return EncryptedChunk(
        object_id=object_id,
        chunk_id=chunk_id,
        algorithm="AES-256-GCM",
        key_id="key-1",
        nonce=b"\x03" * 12,
        ciphertext=b"\x04" * 32,
        plaintext_size=16,
        plaintext_sha256="a" * 64,
    )


def test_submission_accepts_subset_of_delta_added_chunks():
    delta = make_delta((uid(10), uid(11), uid(12)))
    submission = make_submission(
        delta,
        (make_encrypted_chunk(uid(10)), make_encrypted_chunk(uid(12))),
    )
    assert tuple(chunk.chunk_id for chunk in submission.chunks) == (uid(10), uid(12))


def test_submission_accepts_empty_payload_for_reuse_only_delta():
    delta = make_delta((uid(10), uid(11)))
    submission = make_submission(delta, ())
    assert submission.chunks == ()


def test_submission_accepts_empty_payload_for_empty_delta():
    delta = make_delta(())
    submission = make_submission(delta, ())
    assert submission.chunks == ()


def test_submission_rejects_chunk_not_referenced_by_delta_added_chunks():
    delta = make_delta((uid(10), uid(11)))
    with pytest.raises(ValueError, match="Delta.added_chunks"):
        make_submission(delta, (make_encrypted_chunk(uid(99)),))


def test_submission_still_rejects_chunk_from_another_object():
    delta = make_delta((uid(10),))
    with pytest.raises(ValueError, match="Delta Object"):
        make_submission(
            delta,
            (make_encrypted_chunk(uid(10), object_id="object-2"),),
        )


def test_submission_still_rejects_duplicate_chunk_ids():
    delta = make_delta((uid(10),))
    chunk = make_encrypted_chunk(uid(10))
    with pytest.raises(ValueError, match="duplicate chunk_id"):
        make_submission(delta, (chunk, chunk))
