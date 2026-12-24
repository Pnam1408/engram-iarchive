"""Coordinate verification, staging, and ingestion of encrypted chunks."""

from dataclasses import dataclass
import hashlib
import json
from typing import Protocol

from engram.application.coordination import ObjectLockManager
from engram.application.models import (
    CiphertextStatus,
    PendingCommitStatus,
    PendingStorageStatus,
    StorageSubmission,
)
from engram.application.registry import PendingChunkRegistry
from engram.application.staging import SubmissionStagingService
from engram.application.verification.chunk_availability_checker import (
    ChunkAvailabilityChecker,
)
from engram.application.verification.encrypted_chunk_root_verifier import (
    EncryptedChunkRootVerifier,
)
from engram.metadata.database import MetadataDB
from engram.metadata.logical.models import VersionDelta
from engram.metadata.pending.repositories import PendingVersionRepository
from engram.processing.artifacts import EncryptedChunk
from engram.processing.payload.format import encode_record


class GenerationIngestionPort(Protocol):
    """Application-facing port for submission-aware idempotent ingestion."""

    def accept_submission(
        self,
        *,
        object_id: str,
        version_id: str,
        fingerprint: bytes,
        chunks: tuple[EncryptedChunk, ...],
    ) -> object:
        """Accept one verified submission without duplicate chunk appends."""
        ...


class EncryptedChunkIngestionError(Exception):
    """Base error for encrypted chunk ingestion."""


class PendingVersionNotAdmissibleError(EncryptedChunkIngestionError):
    """The target PendingVersion is missing or no longer ingestible."""


class PendingSubmissionMismatchError(EncryptedChunkIngestionError):
    """The supplied Delta/submission differs from the admitted candidate."""


class InvalidEncryptedChunkSubmissionError(EncryptedChunkIngestionError):
    """First-time ciphertext does not match the signed commitment."""


class ConflictingEncryptedChunkRetryError(EncryptedChunkIngestionError):
    """A retry conflicts with a submission that was already verified."""


class ChunkAvailabilityError(EncryptedChunkIngestionError):
    """One or more ChunkRefs have no available data source."""


class GenerationIngestionError(EncryptedChunkIngestionError):
    """The Generation pipeline failed to accept the staged chunks."""


@dataclass(frozen=True, slots=True)
class EncryptedChunkIngestionResult:
    version_id: str
    submitted_chunk_ids: frozenset[str]
    accepted_chunk_count: int
    ciphertext_verified: bool
    availability_satisfied: bool
    forwarded_to_generation: bool
    generation_outcome: object | None = None


class EncryptedChunkIngestionService:
    """Verify, durably stage, register, and forward an admitted submission.

    The service serializes work per Object. It does not commit a logical
    Version and does not mark physical storage READY; those are separate
    lifecycle operations.
    """

    def __init__(
        self,
        db: MetadataDB,
        root_verifier: EncryptedChunkRootVerifier,
        availability_checker: ChunkAvailabilityChecker,
        staging_service: SubmissionStagingService,
        pending_chunk_registry: PendingChunkRegistry,
        pending_version_repository: PendingVersionRepository,
        lock_manager: ObjectLockManager,
        generation_manager: GenerationIngestionPort,
    ) -> None:
        dependencies = (
            ("db", db),
            ("root_verifier", root_verifier),
            ("availability_checker", availability_checker),
            ("staging_service", staging_service),
            ("pending_chunk_registry", pending_chunk_registry),
            ("pending_version_repository", pending_version_repository),
            ("lock_manager", lock_manager),
            ("generation_manager", generation_manager),
        )
        for name, dependency in dependencies:
            if dependency is None:
                raise TypeError(f"{name} is required")

        if not callable(getattr(lock_manager, "lock_for", None)):
            raise TypeError("lock_manager must provide lock_for()")
        if not callable(getattr(generation_manager, "accept_submission", None)):
            raise TypeError("generation_manager must provide accept_submission()")

        self._db = db
        self._root_verifier = root_verifier
        self._availability = availability_checker
        self._staging = staging_service
        self._pending_chunks = pending_chunk_registry
        self._pending_versions = pending_version_repository
        self._locks = lock_manager
        self._generation_manager = generation_manager

    def ingest(
        self,
        delta: VersionDelta,
        chunks: tuple[EncryptedChunk, ...],
        submission: StorageSubmission,
    ) -> EncryptedChunkIngestionResult:
        """Ingest ciphertext for an already-admitted PendingVersion.

        Staging and registry operations are idempotent. Generation ingestion
        must also be idempotent because a process may fail after the Generation
        manager accepts data but before the caller receives the result.
        """
        if not isinstance(delta, VersionDelta):
            raise TypeError("delta must be a VersionDelta")
        if not isinstance(submission, StorageSubmission):
            raise TypeError("submission must be a StorageSubmission")
        if not isinstance(chunks, tuple):
            raise TypeError("chunks must be a tuple")
        if any(not isinstance(chunk, EncryptedChunk) for chunk in chunks):
            raise TypeError("all chunks must be EncryptedChunk instances")

        with self._locks.lock_for(delta.object_id):
            pending = self._pending_versions.get(delta.object_id, delta.sequence)
            if pending is None:
                raise PendingVersionNotAdmissibleError(
                    f"No PendingVersion for {delta.object_id!r}/{delta.sequence}"
                )

            # Bind the upload to the exact candidate admitted earlier.
            if pending.delta != delta or pending.storage_submission != submission:
                raise PendingSubmissionMismatchError(
                    "Supplied Delta or StorageSubmission differs from admitted PendingVersion"
                )

            if pending.commit_status is not PendingCommitStatus.PENDING:
                raise PendingVersionNotAdmissibleError(
                    f"PendingVersion is not ingestible: {pending.commit_status.value}"
                )
            if pending.ciphertext_status is CiphertextStatus.INVALID:
                raise PendingVersionNotAdmissibleError(
                    "PendingVersion ciphertext was previously marked INVALID"
                )
            if pending.storage_status is PendingStorageStatus.UNRECOVERABLE:
                raise PendingVersionNotAdmissibleError(
                    "PendingVersion storage is UNRECOVERABLE"
                )

            submitted_chunk_ids = frozenset(chunk.chunk_id for chunk in chunks)

            # Persist RECEIVING before doing work so interrupted uploads can be
            # recognized and retried. VERIFIED is never downgraded.
            if pending.ciphertext_status is CiphertextStatus.NOT_RECEIVED:
                self._update_status(
                    delta.object_id,
                    delta.sequence,
                    ciphertext_status=CiphertextStatus.RECEIVING,
                )

            # A False result is a conclusive commitment mismatch. Exceptions
            # are operational failures and leave the status RECEIVING.
            if not self._root_verifier.verify(delta, chunks, submission):
                current = self._pending_versions.get(delta.object_id, delta.sequence)
                if (
                    current is not None
                    and current.ciphertext_status is CiphertextStatus.RECEIVING
                ):
                    self._update_status(
                        delta.object_id,
                        delta.sequence,
                        ciphertext_status=CiphertextStatus.INVALID,
                    )
                    raise InvalidEncryptedChunkSubmissionError(
                        "Encrypted chunks do not match StorageSubmission commitment"
                    )
                # A bad retry must not invalidate a submission whose ciphertext
                # was already verified and durably staged.
                raise ConflictingEncryptedChunkRetryError(
                    "Retry ciphertext conflicts with the already verified submission"
                )

            # stage() verifies existing finalized data on retry, so it is safe
            # to call for both RECEIVING and VERIFIED submissions.
            self._staging.stage(delta, submission, chunks)

            current = self._pending_versions.get(delta.object_id, delta.sequence)
            if current is None:
                raise PendingVersionNotAdmissibleError(
                    "PendingVersion disappeared after staging"
                )
            if current.ciphertext_status is CiphertextStatus.RECEIVING:
                self._update_status(
                    delta.object_id,
                    delta.sequence,
                    ciphertext_status=CiphertextStatus.VERIFIED,
                )
            elif current.ciphertext_status is not CiphertextStatus.VERIFIED:
                raise PendingVersionNotAdmissibleError(
                    f"Unexpected ciphertext status: {current.ciphertext_status.value}"
                )

            # Registry publication happens only after durable staging and the
            # VERIFIED status. register_submission() is itself batch-atomic and
            # idempotent in the current implementation.
            self._pending_chunks.register_submission(
                object_id=delta.object_id,
                source_version_id=delta.version_id,
                chunk_ids=submitted_chunk_ids,
            )

            # Check after staging so the current submission and earlier pending
            # sources are both discoverable by ChunkAvailabilityChecker.
            if not self._availability.check(delta, submitted_chunk_ids):
                raise ChunkAvailabilityError(
                    "One or more ChunkRefs are not available; ciphertext remains VERIFIED"
                )

            # READY means physical durability has already been established by
            # the Generation/physical-readiness workflow. Do not enqueue again.
            current = self._pending_versions.get(delta.object_id, delta.sequence)
            if current is None:
                raise PendingVersionNotAdmissibleError(
                    "PendingVersion disappeared before Generation ingestion"
                )

            if current.storage_status is PendingStorageStatus.READY:
                return EncryptedChunkIngestionResult(
                    version_id=delta.version_id,
                    submitted_chunk_ids=submitted_chunk_ids,
                    accepted_chunk_count=0,
                    ciphertext_verified=True,
                    availability_satisfied=True,
                    forwarded_to_generation=False,
                )

            # Every non-READY submission receives a durable ingestion receipt,
            # including an empty/reuse-only submission. The Generation
            # Coordinator decides whether any physical append is necessary.
            forwarded = bool(chunks)
            if forwarded and current.storage_status is PendingStorageStatus.NOT_STARTED:
                self._update_status(
                    delta.object_id,
                    delta.sequence,
                    storage_status=PendingStorageStatus.IN_PROGRESS,
                )

            fingerprint = self._submission_fingerprint(delta, submission, chunks)
            try:
                generation_outcome = self._generation_manager.accept_submission(
                    object_id=delta.object_id,
                    version_id=delta.version_id,
                    fingerprint=fingerprint,
                    chunks=chunks,
                )
            except Exception as exc:
                # Keep IN_PROGRESS: the coordinator may have committed its
                # Buffer append before this caller observed a failure. Its
                # PREPARED receipt makes the next invocation recoverable.
                raise GenerationIngestionError(
                    "Generation pipeline failed to accept encrypted submission"
                ) from exc

            return EncryptedChunkIngestionResult(
                version_id=delta.version_id,
                submitted_chunk_ids=submitted_chunk_ids,
                accepted_chunk_count=len(chunks),
                ciphertext_verified=True,
                availability_satisfied=True,
                forwarded_to_generation=forwarded,
                generation_outcome=generation_outcome,
            )

    @staticmethod
    def _submission_fingerprint(
        delta: VersionDelta,
        submission: StorageSubmission,
        chunks: tuple[EncryptedChunk, ...],
    ) -> bytes:
        """Return a stable digest binding the complete admitted upload input.

        The payload format is explicitly versioned. Delta collections and
        encrypted records are canonicalized so transport ordering cannot turn
        an otherwise identical retry into a conflict.
        """
        records = []
        for chunk in sorted(chunks, key=lambda item: item.chunk_id):
            record = encode_record(chunk)
            records.append(
                {
                    "chunk_id": chunk.chunk_id,
                    "record_hash": hashlib.sha256(record).hexdigest(),
                    "record_length": len(record),
                    # This value is staged as logical content metadata but is
                    # intentionally not part of the physical record encoding.
                    "plaintext_sha256": chunk.plaintext_sha256,
                }
            )

        payload = {
            "protocol": "ENGRAM-SUBMISSION-INGESTION-FINGERPRINT/1",
            "object_id": delta.object_id,
            "version_id": delta.version_id,
            "sequence": delta.sequence,
            "created_at": delta.created_at,
            "added_chunks": [
                {
                    "chunk_ref_id": item.chunk_ref_id,
                    "chunk_id": item.chunk_id,
                    "order_key": item.order_key,
                }
                for item in sorted(delta.added_chunks, key=lambda item: item.chunk_ref_id)
            ],
            "removed_chunk_ref_ids": sorted(delta.removed_chunk_ref_ids),
            "storage_submission": {
                "version_id": submission.version_id,
                "encrypted_chunk_root": submission.encrypted_chunk_root.hex(),
                "signature": submission.signature.hex(),
            },
            "records": records,
        }
        canonical = json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("ascii")
        return hashlib.sha256(canonical).digest()

    def _update_status(
        self,
        object_id: str,
        sequence: int,
        *,
        ciphertext_status: CiphertextStatus | None = None,
        storage_status: PendingStorageStatus | None = None,
    ) -> None:
        with self._db.batch() as batch:
            self._pending_versions.update_status(
                object_id,
                sequence,
                ciphertext_status=ciphertext_status,
                storage_status=storage_status,
                batch=batch,
            )
            batch.commit()
