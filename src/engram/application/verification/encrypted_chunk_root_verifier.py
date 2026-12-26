"""Verify uploaded encrypted chunks against a StorageSubmission root."""

import hashlib

from engram.contract import StorageSubmission
from engram.commitment.encrypted_chunks import (
    EncryptedChunkCommitmentEntry,
    EncryptedChunkCommitmentService,
)
from engram.metadata.logical.models import VersionDelta
from engram.processing.artifacts import EncryptedChunk
from engram.processing.exceptions import PayloadError
from engram.processing.payload.format import encode_record


class EncryptedChunkRootVerifier:
    """Verify the actual encrypted chunk set against a signed root."""

    def __init__(
        self,
        commitment_service: EncryptedChunkCommitmentService,
    ) -> None:
        self._commitments = commitment_service

    def verify(
        self,
        delta: VersionDelta,
        chunks: tuple[EncryptedChunk, ...],
        submission: StorageSubmission,
    ) -> bool:
        if not isinstance(delta, VersionDelta):
            return False

        if not isinstance(submission, StorageSubmission):
            return False

        if not isinstance(chunks, tuple):
            return False

        if any(not isinstance(chunk, EncryptedChunk) for chunk in chunks):
            return False

        # Ensure the submission belongs to this VersionDelta.
        if submission.version_id != delta.version_id:
            return False

        # Derive the expected unique chunk set from VersionDelta.
        expected_chunk_ids = {chunk_ref.chunk_id for chunk_ref in delta.added_chunks}

        actual_chunk_ids = [chunk.chunk_id for chunk in chunks]

        # A chunk must be uploaded exactly once.
        if len(actual_chunk_ids) != len(set(actual_chunk_ids)):
            return False

        # Every uploaded chunk must belong to the expected Object.
        if any(chunk.object_id != delta.object_id for chunk in chunks):
            return False

        # Reject unexpected chunks.
        if not set(actual_chunk_ids).issubset(expected_chunk_ids):
            return False

        entries: list[EncryptedChunkCommitmentEntry] = []

        for chunk in chunks:
            try:
                encoded_record = encode_record(chunk)
                record_hash = hashlib.sha256(encoded_record).digest()
                content_hash = bytes.fromhex(chunk.plaintext_sha256)
            except (PayloadError, TypeError, ValueError, OverflowError):
                return False

            entries.append(
                EncryptedChunkCommitmentEntry(
                    object_id=chunk.object_id,
                    chunk_id=chunk.chunk_id,
                    content_hash=content_hash,
                    record_hash=record_hash,
                )
            )

        return self._commitments.verify_root(
            tuple(entries),
            submission.encrypted_chunk_root,
        )
