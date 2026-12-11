"""Coordinate verification, staging, and ingestion of encrypted chunks."""

from dataclasses import dataclass
from typing import Protocol

from engram.application.models.storage_submission import StorageSubmission
from engram.application.staging import SubmissionStagingService
from engram.application.verification.chunk_availability_checker import (
    ChunkAvailabilityChecker,
)
from engram.application.verification.encrypted_chunk_root_verifier import (
    EncryptedChunkRootVerifier,
)
from engram.metadata.logical.models import VersionDelta
from engram.processing.artifacts import EncryptedChunk


class GenerationIngestionPort(Protocol):
    """Application-facing port for accepting durably staged chunks."""

    def accept_verified_chunks(
        self,
        chunks: tuple[EncryptedChunk, ...],
    ) -> None:
        """Accept all chunks atomically or accept none.

        Implementations may distribute chunks across multiple Generations.
        This operation does not imply that physical storage is complete.
        """
        ...


class EncryptedChunkIngestionError(Exception):
    """Base error for encrypted chunk ingestion."""


class InvalidEncryptedChunkSubmissionError(EncryptedChunkIngestionError):
    """Uploaded encrypted chunks do not match the signed commitment."""


class ChunkAvailabilityError(EncryptedChunkIngestionError):
    """One or more ChunkRefs have no available data source."""


@dataclass(frozen=True, slots=True)
class EncryptedChunkIngestionResult:
    version_id: str
    submitted_chunk_ids: frozenset[str]
    accepted_chunk_count: int


class EncryptedChunkIngestionService:
    """Verify, durably stage, and forward encrypted chunks."""

    def __init__(
        self,
        root_verifier: EncryptedChunkRootVerifier,
        availability_checker: ChunkAvailabilityChecker,
        staging_service: SubmissionStagingService,
        generation_manager: GenerationIngestionPort,
    ) -> None:
        for name, dependency in (
            ("root_verifier", root_verifier),
            ("availability_checker", availability_checker),
            ("staging_service", staging_service),
            ("generation_manager", generation_manager),
        ):
            if dependency is None:
                raise TypeError(f"{name} is required")

        self._root_verifier = root_verifier
        self._availability = availability_checker
        self._staging = staging_service
        self._generation_manager = generation_manager

    def ingest(
        self,
        delta: VersionDelta,
        chunks: tuple[EncryptedChunk, ...],
        submission: StorageSubmission,
    ) -> EncryptedChunkIngestionResult:
        """Verify, stage, and forward an encrypted chunk submission."""

        if not isinstance(delta, VersionDelta):
            raise TypeError("delta must be a VersionDelta")

        if not isinstance(submission, StorageSubmission):
            raise TypeError("submission must be a StorageSubmission")

        if not isinstance(chunks, tuple):
            raise TypeError("chunks must be a tuple")

        # Step 1: Verify the actual uploaded data against the signed root.
        if not self._root_verifier.verify(
            delta,
            chunks,
            submission,
        ):
            raise InvalidEncryptedChunkSubmissionError(
                "Encrypted chunks do not match StorageSubmission root"
            )

        submitted_chunk_ids = frozenset(chunk.chunk_id for chunk in chunks)

        # Step 2: Ensure every ChunkRef has an available data source.
        if not self._availability.check(
            delta,
            submitted_chunk_ids,
        ):
            raise ChunkAvailabilityError("One or more ChunkRefs are not available")

        # Step 3: Durably stage the verified submission.
        #
        # No chunk is forwarded to the Generation pipeline before
        # this operation completes successfully.
        self._staging.stage(
            delta,
            submission,
            chunks,
        )

        # Step 4: Forward the chunks to the Generation pipeline.
        #
        # Empty submissions are valid. All required chunks may already
        # be available from existing storage.
        if chunks:
            self._generation_manager.accept_verified_chunks(chunks)

        return EncryptedChunkIngestionResult(
            version_id=delta.version_id,
            submitted_chunk_ids=submitted_chunk_ids,
            accepted_chunk_count=len(chunks),
        )
