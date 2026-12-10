"""Coordinate verification and ingestion of encrypted chunks."""

from dataclasses import dataclass
from typing import Protocol

from engram.application.models.storage_submission import StorageSubmission
from engram.application.verification.chunk_availability_checker import (
    ChunkAvailabilityChecker,
)
from engram.application.verification.encrypted_chunk_root_verifier import (
    EncryptedChunkRootVerifier,
)
from engram.metadata.logical.models import VersionDelta


class EncryptedChunkLike(Protocol):
    """Minimum chunk attributes required by this service."""

    object_id: str
    chunk_id: str


class GenerationIngestionPort(Protocol):
    """Application-facing port for accepting verified encrypted chunks."""

    def accept_verified_chunks(
        self,
        chunks: tuple[EncryptedChunkLike, ...],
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
    """Verify and forward encrypted chunks to the Generation pipeline."""

    def __init__(
        self,
        root_verifier: EncryptedChunkRootVerifier,
        availability_checker: ChunkAvailabilityChecker,
        generation_manager: GenerationIngestionPort,
    ) -> None:
        for name, dependency in (
            ("root_verifier", root_verifier),
            ("availability_checker", availability_checker),
            ("generation_manager", generation_manager),
        ):
            if dependency is None:
                raise TypeError(f"{name} is required")

        self._root_verifier = root_verifier
        self._availability = availability_checker
        self._generation_manager = generation_manager

    def ingest(
        self,
        delta: VersionDelta,
        chunks: tuple[EncryptedChunkLike, ...],
        submission: StorageSubmission,
    ) -> EncryptedChunkIngestionResult:
        """Verify a submission and accept its new encrypted chunks."""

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

        # Step 2: Check that every ChunkRef is backed either by this
        # verified submission or by an existing readable placement.
        if not self._availability.check(
            delta,
            submitted_chunk_ids,
        ):
            raise ChunkAvailabilityError("One or more ChunkRefs are not available")

        # Step 3: Only after all verification succeeds, forward the
        # complete submission to the Generation pipeline.
        #
        # An empty submission is valid when every required chunk already
        # exists in storage (or the Delta has no added chunks).
        if chunks:
            self._generation_manager.accept_verified_chunks(chunks)

        return EncryptedChunkIngestionResult(
            version_id=delta.version_id,
            submitted_chunk_ids=submitted_chunk_ids,
            accepted_chunk_count=len(chunks),
        )
