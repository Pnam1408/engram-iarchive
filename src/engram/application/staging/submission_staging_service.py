from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable
from typing import Any

from engram.contract import StorageSubmission
from .models import (
    StagedRecord,
    StagedSubmission,
    VerifiedStagedChunk,
)
from .ports import SubmissionStagingStore
from engram.metadata.logical.models import VersionDelta
from engram.processing.artifacts import EncryptedChunk
from engram.processing.payload.format import encode_record


class SubmissionStagingError(Exception):
    """Base error for Submission Staging."""


class InvalidStagingSubmissionError(SubmissionStagingError):
    """The supplied Delta, submission, or chunks are inconsistent."""


class StagingConflictError(SubmissionStagingError):
    """A finalized submission exists with different content."""


class StagingIntegrityError(SubmissionStagingError):
    """An existing staged submission is malformed or corrupted."""


class SubmissionStagingService:
    """Durably stage an already-verified encrypted chunk submission.

    The service does not verify the Merkle root. Its caller must invoke
    EncryptedChunkRootVerifier before calling stage().
    """

    MANIFEST_FORMAT_VERSION = 2
    MANIFEST_STATUS = "COMPLETE"

    def __init__(
        self,
        store: SubmissionStagingStore,
        *,
        clock: Callable[[], int] | None = None,
    ) -> None:
        if store is None:
            raise TypeError("store is required")

        self._store = store
        self._clock = clock or self._unix_time_ms

    @staticmethod
    def _unix_time_ms() -> int:
        return time.time_ns() // 1_000_000

    def stage(
        self,
        delta: VersionDelta,
        submission: StorageSubmission,
        chunks: tuple[EncryptedChunk, ...],
    ) -> StagedSubmission:
        """Stage all newly uploaded records and publish the submission.

        Uploaded chunk IDs must be a subset of the chunk IDs referenced
        by delta.added_chunks. Reused chunks are not staged again.
        """
        self._validate_input(delta, submission, chunks)

        if self._store.exists(delta.object_id, delta.version_id):
            return self._validate_existing(
                delta,
                submission,
                chunks,
            )

        temporary_id = self._store.create_temporary(
            delta.object_id,
            delta.version_id,
        )

        try:
            records: list[StagedRecord] = []
            total_bytes = 0

            # Canonical order makes the manifest deterministic.
            for chunk in sorted(chunks, key=lambda item: item.chunk_id):
                encoded = encode_record(chunk)
                if not isinstance(encoded, bytes):
                    raise InvalidStagingSubmissionError(
                        "encode_record must return bytes"
                    )

                record_hash = hashlib.sha256(encoded).digest()
                record_file = self._store.write_record(
                    temporary_id,
                    chunk.chunk_id,
                    encoded,
                )

                records.append(
                    StagedRecord(
                        chunk_id=chunk.chunk_id,
                        content_hash=self._content_hash_from_chunk(chunk),
                        record_hash=record_hash,
                        record_length=len(encoded),
                        record_file=record_file,
                    )
                )
                total_bytes += len(encoded)

            completed_at = self._clock()

            staged = StagedSubmission(
                object_id=delta.object_id,
                version_id=delta.version_id,
                encrypted_chunk_root=submission.encrypted_chunk_root,
                records=tuple(records),
                total_bytes=total_bytes,
                completed_at=completed_at,
            )

            manifest = self._serialize_manifest(staged)
            self._store.write_manifest(temporary_id, manifest)

            try:
                self._store.finalize(
                    temporary_id,
                    delta.object_id,
                    delta.version_id,
                )
            except FileExistsError:
                # Another attempt may have published the same submission.
                # Accept it only after verifying its complete contents.
                if not self._store.exists(
                    delta.object_id,
                    delta.version_id,
                ):
                    raise

                return self._validate_existing(
                    delta,
                    submission,
                    chunks,
                )

            return staged

        except Exception:
            # If finalize already published the directory, the temporary
            # identifier no longer exists and discard_temporary is a no-op.
            self._store.discard_temporary(temporary_id)
            raise

    # ------------------------------------------------------------------
    # Input validation
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_input(
        delta: VersionDelta,
        submission: StorageSubmission,
        chunks: tuple[EncryptedChunk, ...],
    ) -> None:
        if not isinstance(delta, VersionDelta):
            raise TypeError("delta must be a VersionDelta")

        if not isinstance(submission, StorageSubmission):
            raise TypeError("submission must be a StorageSubmission")

        if not isinstance(chunks, tuple):
            raise TypeError("chunks must be a tuple")

        if submission.version_id != delta.version_id:
            raise InvalidStagingSubmissionError(
                "StorageSubmission version_id does not match VersionDelta"
            )

        if any(not isinstance(chunk, EncryptedChunk) for chunk in chunks):
            raise TypeError("all chunks must be EncryptedChunk instances")

        expected_chunk_ids = {chunk_ref.chunk_id for chunk_ref in delta.added_chunks}
        actual_chunk_ids = [chunk.chunk_id for chunk in chunks]

        if len(actual_chunk_ids) != len(set(actual_chunk_ids)):
            raise InvalidStagingSubmissionError(
                "Submission contains duplicate chunk IDs"
            )

        if any(chunk.object_id != delta.object_id for chunk in chunks):
            raise InvalidStagingSubmissionError(
                "A submitted chunk belongs to another Object"
            )

        if not set(actual_chunk_ids).issubset(expected_chunk_ids):
            raise InvalidStagingSubmissionError(
                "Submission contains a chunk not referenced by VersionDelta"
            )

    @staticmethod
    def _content_hash_from_chunk(chunk: EncryptedChunk) -> bytes:
        try:
            content_hash = bytes.fromhex(chunk.plaintext_sha256)
        except (TypeError, ValueError) as exc:
            raise InvalidStagingSubmissionError(
                f"Invalid plaintext SHA-256 for chunk: {chunk.chunk_id}"
            ) from exc

        if len(content_hash) != 32:
            raise InvalidStagingSubmissionError(
                f"Invalid plaintext SHA-256 length for chunk: {chunk.chunk_id}"
            )

        return content_hash

    # ------------------------------------------------------------------
    # Manifest serialization
    # ------------------------------------------------------------------

    @classmethod
    def _serialize_manifest(
        cls,
        staged: StagedSubmission,
    ) -> bytes:
        payload = {
            "format_version": cls.MANIFEST_FORMAT_VERSION,
            "object_id": staged.object_id,
            "version_id": staged.version_id,
            "encrypted_chunk_root": staged.encrypted_chunk_root.hex(),
            "status": cls.MANIFEST_STATUS,
            "record_count": len(staged.records),
            "total_bytes": staged.total_bytes,
            "completed_at": staged.completed_at,
            "records": [
                {
                    "chunk_id": record.chunk_id,
                    "content_hash": record.content_hash.hex(),
                    "record_hash": record.record_hash.hex(),
                    "record_length": record.record_length,
                    "record_file": record.record_file,
                }
                for record in staged.records
            ],
        }

        return json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")

    # ------------------------------------------------------------------
    # Idempotency and integrity
    # ------------------------------------------------------------------

    def _validate_existing(
        self,
        delta: VersionDelta,
        submission: StorageSubmission,
        chunks: tuple[EncryptedChunk, ...],
    ) -> StagedSubmission:
        try:
            manifest_bytes = self._store.read_manifest(
                delta.object_id,
                delta.version_id,
            )
            payload = json.loads(manifest_bytes)

            staged = self._deserialize_manifest(payload)

            if staged.object_id != delta.object_id:
                raise StagingIntegrityError(
                    "Staged manifest has an incorrect object_id"
                )

            if staged.version_id != delta.version_id:
                raise StagingIntegrityError(
                    "Staged manifest has an incorrect version_id"
                )

            if staged.encrypted_chunk_root != submission.encrypted_chunk_root:
                raise StagingConflictError(
                    "Existing staging has a different encrypted chunk root"
                )

            expected: dict[str, tuple[bytes, bytes, int]] = {}

            for chunk in chunks:
                encoded = encode_record(chunk)
                record_hash = hashlib.sha256(encoded).digest()
                content_hash = self._content_hash_from_chunk(chunk)

                expected[chunk.chunk_id] = (
                    content_hash,
                    record_hash,
                    len(encoded),
                )

            actual = {
                record.chunk_id: (
                    record.content_hash,
                    record.record_hash,
                    record.record_length,
                )
                for record in staged.records
            }

            if actual != expected:
                raise StagingConflictError(
                    "Existing staging contains different encrypted records"
                )

            # Verify the actual persisted bytes, not just the manifest.
            for record in staged.records:
                persisted = self._store.read_record(
                    delta.object_id,
                    delta.version_id,
                    record.chunk_id,
                )

                if len(persisted) != record.record_length:
                    raise StagingIntegrityError(
                        f"Staged record length mismatch: {record.chunk_id}"
                    )

                if hashlib.sha256(persisted).digest() != record.record_hash:
                    raise StagingIntegrityError(
                        f"Staged record hash mismatch: {record.chunk_id}"
                    )

            return staged

        except (StagingConflictError, StagingIntegrityError):
            raise
        except (KeyError, TypeError, ValueError, UnicodeDecodeError) as exc:
            raise StagingIntegrityError(
                "Existing staging manifest is malformed"
            ) from exc
        except FileNotFoundError as exc:
            raise StagingIntegrityError(
                "Existing staging is incomplete or missing data"
            ) from exc

    @classmethod
    def _deserialize_manifest(
        cls,
        payload: Any,
    ) -> StagedSubmission:
        if not isinstance(payload, dict):
            raise StagingIntegrityError("Manifest must be a JSON object")

        if payload.get("format_version") != cls.MANIFEST_FORMAT_VERSION:
            raise StagingIntegrityError("Unsupported staging manifest version")

        if payload.get("status") != cls.MANIFEST_STATUS:
            raise StagingIntegrityError("Staging manifest is not COMPLETE")

        raw_records = payload["records"]
        if not isinstance(raw_records, list):
            raise StagingIntegrityError("Manifest records must be a list")

        records: list[StagedRecord] = []

        for item in raw_records:
            if not isinstance(item, dict):
                raise StagingIntegrityError("Invalid record entry")

            records.append(
                StagedRecord(
                    chunk_id=item["chunk_id"],
                    content_hash=bytes.fromhex(item["content_hash"]),
                    record_hash=bytes.fromhex(item["record_hash"]),
                    record_length=item["record_length"],
                    record_file=item["record_file"],
                )
            )

        if payload["record_count"] != len(records):
            raise StagingIntegrityError("Manifest record_count mismatch")

        staged = StagedSubmission(
            object_id=payload["object_id"],
            version_id=payload["version_id"],
            encrypted_chunk_root=bytes.fromhex(payload["encrypted_chunk_root"]),
            records=tuple(records),
            total_bytes=payload["total_bytes"],
            completed_at=payload["completed_at"],
        )

        return staged

    def _read_verified_staged_record(
        self,
        object_id: str,
        version_id: str,
        chunk_id: str,
    ) -> tuple[bytes, StagedRecord] | None:
        if not isinstance(object_id, str) or not object_id.strip():
            raise ValueError("object_id must be a non-empty string")

        if not isinstance(version_id, str) or not version_id.strip():
            raise ValueError("version_id must be a non-empty string")

        if not isinstance(chunk_id, str) or not chunk_id.strip():
            raise ValueError("chunk_id must be a non-empty string")

        if not self._store.exists(object_id, version_id):
            return None

        try:
            manifest_bytes = self._store.read_manifest(
                object_id,
                version_id,
            )
            payload = json.loads(manifest_bytes)
            staged = self._deserialize_manifest(payload)

            if staged.object_id != object_id:
                raise StagingIntegrityError(
                    "Staged manifest has an incorrect object_id"
                )

            if staged.version_id != version_id:
                raise StagingIntegrityError(
                    "Staged manifest has an incorrect version_id"
                )

            staged_record = next(
                (record for record in staged.records if record.chunk_id == chunk_id),
                None,
            )

            if staged_record is None:
                return None

            record_bytes = self._store.read_record(
                object_id,
                version_id,
                chunk_id,
            )

            if len(record_bytes) != staged_record.record_length:
                raise StagingIntegrityError(
                    f"Staged record length mismatch: {chunk_id}"
                )

            if hashlib.sha256(record_bytes).digest() != staged_record.record_hash:
                raise StagingIntegrityError(f"Staged record hash mismatch: {chunk_id}")

            return record_bytes, staged_record

        except StagingIntegrityError:
            raise
        except FileNotFoundError as exc:
            raise StagingIntegrityError(
                "Staged submission or record is incomplete"
            ) from exc
        except (KeyError, TypeError, ValueError, UnicodeDecodeError) as exc:
            raise StagingIntegrityError(
                "Staged submission manifest is malformed"
            ) from exc

    def read_verified_record(
        self,
        object_id: str,
        version_id: str,
        chunk_id: str,
    ) -> bytes | None:
        """Read one staged record and verify it against its manifest."""
        result = self._read_verified_staged_record(
            object_id,
            version_id,
            chunk_id,
        )

        if result is None:
            return None

        record_bytes, _ = result
        return record_bytes

    def read_verified_chunk(
        self,
        object_id: str,
        version_id: str,
        chunk_id: str,
    ) -> VerifiedStagedChunk | None:
        """Read a verified staged record together with its content hash."""
        result = self._read_verified_staged_record(
            object_id,
            version_id,
            chunk_id,
        )

        if result is None:
            return None

        record_bytes, staged_record = result

        return VerifiedStagedChunk(
            record_bytes=record_bytes,
            content_hash=staged_record.content_hash,
        )
