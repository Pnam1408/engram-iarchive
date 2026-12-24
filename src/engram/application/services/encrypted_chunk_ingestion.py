"""Coordinate verification, staging, and ingestion of encrypted chunks."""

from dataclasses import dataclass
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


class GenerationIngestionPort(Protocol):
    """Application-facing port for idempotent Generation ingestion."""

    def accept_verified_chunks(
        self,
        chunks: tuple[EncryptedChunk, ...],
    ) -> object:
        """Accept chunks idempotently; repeated calls must not duplicate work.

        Implementations may return an append/seal outcome for orchestration;
        callers that only need acceptance may ignore it.
        """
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
        if not callable(getattr(generation_manager, "accept_verified_chunks", None)):
            raise TypeError("generation_manager must provide accept_verified_chunks()")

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

            forwarded = bool(chunks)
            generation_outcome = None
            if forwarded:
                if current.storage_status is PendingStorageStatus.NOT_STARTED:
                    self._update_status(
                        delta.object_id,
                        delta.sequence,
                        storage_status=PendingStorageStatus.IN_PROGRESS,
                    )

                try:
                    generation_outcome = self._generation_manager.accept_verified_chunks(chunks)
                except Exception as exc:
                    # Keep IN_PROGRESS: the Generation manager may have
                    # accepted some/all data before the exception. Retry must
                    # therefore be idempotent at the Generation boundary.
                    raise GenerationIngestionError(
                        "Generation pipeline failed to accept verified chunks"
                    ) from exc

            return EncryptedChunkIngestionResult(
                version_id=delta.version_id,
                submitted_chunk_ids=submitted_chunk_ids,
                accepted_chunk_count=len(chunks) if forwarded else 0,
                ciphertext_verified=True,
                availability_satisfied=True,
                forwarded_to_generation=forwarded,
                generation_outcome=generation_outcome,
            )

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
