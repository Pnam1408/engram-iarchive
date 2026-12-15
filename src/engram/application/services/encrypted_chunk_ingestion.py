"""Coordinate verification, staging, and ingestion of encrypted chunks."""

from dataclasses import dataclass
from typing import Protocol

from engram.application.models.storage_submission import StorageSubmission
from engram.application.registry import PendingChunkRegistry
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
        """Accept all chunks atomically or accept none."""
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
    """Verify, durably stage, register, and forward encrypted chunks."""

    def __init__(
        self,
        root_verifier: EncryptedChunkRootVerifier,
        availability_checker: ChunkAvailabilityChecker,
        staging_service: SubmissionStagingService,
        pending_chunk_registry: PendingChunkRegistry,
        generation_manager: GenerationIngestionPort,
    ) -> None:
        for name, dependency in (
            ("root_verifier", root_verifier),
            ("availability_checker", availability_checker),
            ("staging_service", staging_service),
            ("pending_chunk_registry", pending_chunk_registry),
            ("generation_manager", generation_manager),
        ):
            if dependency is None:
                raise TypeError(f"{name} is required")

        self._root_verifier = root_verifier
        self._availability = availability_checker
        self._staging = staging_service
        self._pending_chunks = pending_chunk_registry
        self._generation_manager = generation_manager

    def ingest(
        self,
        delta: VersionDelta,
        chunks: tuple[EncryptedChunk, ...],
        submission: StorageSubmission,
    ) -> EncryptedChunkIngestionResult:
        """Verify, stage, register, and forward an encrypted submission."""

        if not isinstance(delta, VersionDelta):
            raise TypeError("delta must be a VersionDelta")

        if not isinstance(submission, StorageSubmission):
            raise TypeError("submission must be a StorageSubmission")

        if not isinstance(chunks, tuple):
            raise TypeError("chunks must be a tuple")

        # Step 1: Verify the uploaded data against the signed root.
        if not self._root_verifier.verify(
            delta,
            chunks,
            submission,
        ):
            raise InvalidEncryptedChunkSubmissionError(
                "Encrypted chunks do not match StorageSubmission root"
            )

        submitted_chunk_ids = frozenset(chunk.chunk_id for chunk in chunks)

        # Step 2: Check that every required ChunkRef has an available source.
        if not self._availability.check(
            delta,
            submitted_chunk_ids,
        ):
            raise ChunkAvailabilityError("One or more ChunkRefs are not available")

        # Step 3: Durably stage the verified submission.
        self._staging.stage(
            delta,
            submission,
            chunks,
        )

        # Step 4: Register only chunks actually included in this submission.
        # The staging operation must complete before these sources become
        # discoverable through PendingChunkSourceResolver.
        self._pending_chunks.register_submission(
            object_id=delta.object_id,
            source_version_id=delta.version_id,
            chunk_ids=submitted_chunk_ids,
        )

        # Step 5: Forward chunks to the Generation pipeline.
        # Physical storage readiness is handled separately.
        if chunks:
            self._generation_manager.accept_verified_chunks(chunks)

        return EncryptedChunkIngestionResult(
            version_id=delta.version_id,
            submitted_chunk_ids=submitted_chunk_ids,
            accepted_chunk_count=len(chunks),
        )
