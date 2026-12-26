from uuid import uuid4

from engram.application.verification.encrypted_chunk_root_verifier import (
    EncryptedChunkRootVerifier,
)
from engram.commitment.encrypted_chunks import (
    EncryptedChunkCommitmentEntry,
    EncryptedChunkCommitmentService,
)
from engram.contract import StorageSubmission
from engram.metadata.logical.models import ChunkRef, VersionDelta
from engram.metadata.logical.services import OrderKeyService
from engram.processing.artifacts import EncryptedChunk
from engram.processing.payload.format import encode_record
import hashlib


def make_chunk(*, plaintext_sha256="a" * 64):
    return EncryptedChunk(
        object_id="object-a",
        chunk_id=str(uuid4()),
        algorithm="AES-256-GCM",
        key_id="key-a",
        nonce=b"n" * 12,
        ciphertext=b"ciphertext",
        plaintext_size=10,
        plaintext_sha256=plaintext_sha256,
    )


def make_delta(chunk):
    return VersionDelta(
        object_id="object-a",
        version_id=str(uuid4()),
        sequence=1,
        added_chunks=(
            ChunkRef(
                chunk_ref_id=str(uuid4()),
                chunk_id=chunk.chunk_id,
                order_key=OrderKeyService().generate_between(None, None),
            ),
        ),
        removed_chunk_ref_ids=(),
        created_at=1,
    )


def make_submission(delta, chunk):
    record_hash = hashlib.sha256(encode_record(chunk)).digest()
    entry = EncryptedChunkCommitmentEntry(
        object_id=chunk.object_id,
        chunk_id=chunk.chunk_id,
        content_hash=bytes.fromhex(chunk.plaintext_sha256),
        record_hash=record_hash,
    )
    root = EncryptedChunkCommitmentService().compute_root((entry,))
    return StorageSubmission(
        version_id=delta.version_id,
        encrypted_chunk_root=root,
        signature=b"s" * 64,
    )


def test_verifier_binds_plaintext_hash_to_signed_root():
    chunk = make_chunk(plaintext_sha256="a" * 64)
    delta = make_delta(chunk)
    submission = make_submission(delta, chunk)
    verifier = EncryptedChunkRootVerifier(EncryptedChunkCommitmentService())

    assert verifier.verify(delta, (chunk,), submission)

    tampered_chunk = EncryptedChunk(
        object_id=chunk.object_id,
        chunk_id=chunk.chunk_id,
        algorithm=chunk.algorithm,
        key_id=chunk.key_id,
        nonce=chunk.nonce,
        ciphertext=chunk.ciphertext,
        plaintext_size=chunk.plaintext_size,
        plaintext_sha256="b" * 64,
    )

    assert not verifier.verify(delta, (tampered_chunk,), submission)
