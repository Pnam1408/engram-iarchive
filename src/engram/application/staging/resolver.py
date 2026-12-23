from __future__ import annotations

from .models import (
    ResolvedStagedChunk,
)
from .submission_staging_service import (
    StagingIntegrityError,
    SubmissionStagingService,
)
from engram.metadata.pending.repositories import (
    PendingChunkSourceRepository,
)
from engram.processing.payload.format import (
    PAYLOAD_FORMAT_VERSION,
    decode_record,
)


class StagedChunkMetadataResolutionError(Exception):
    """Base error for staged chunk metadata resolution."""


class StagedChunkSourceNotFoundError(StagedChunkMetadataResolutionError):
    """No staging source exists for the requested chunk."""


class StagedChunkSourceConflictError(StagedChunkMetadataResolutionError):
    """Multiple staging sources contain conflicting chunk metadata."""


class StagedChunkMetadataResolver:
    """Resolve logical chunk metadata from durable pending staging."""

    def __init__(
        self,
        source_repository: PendingChunkSourceRepository,
        staging_service: SubmissionStagingService,
    ) -> None:
        if source_repository is None:
            raise TypeError("source_repository is required")

        if staging_service is None:
            raise TypeError("staging_service is required")

        self._source_repository = source_repository
        self._staging_service = staging_service

    def resolve(
        self,
        object_id: str,
        chunk_id: str,
    ) -> ResolvedStagedChunk:
        """Resolve one chunk from its registered staging submissions.

        Every registered source is checked. Multiple sources are accepted
        only when they contain identical record bytes and content hashes.
        """
        sources = self._source_repository.list_sources(
            object_id,
            chunk_id,
        )

        if not sources:
            raise StagedChunkSourceNotFoundError(
                f"No staging source registered for chunk {chunk_id}"
            )

        resolved: ResolvedStagedChunk | None = None
        canonical_record_bytes: bytes | None = None

        for source in sources:
            staged_chunk = self._staging_service.read_verified_chunk(
                object_id=source.object_id,
                version_id=source.source_version_id,
                chunk_id=source.chunk_id,
            )

            if staged_chunk is None:
                raise StagingIntegrityError(
                    "PendingChunkSource references a missing staged chunk: "
                    f"object_id={object_id}, "
                    f"chunk_id={chunk_id}, "
                    f"source_version_id={source.source_version_id}"
                )

            record = decode_record(
                staged_chunk.record_bytes,
                expected_format_version=PAYLOAD_FORMAT_VERSION,
            )

            self._validate_decoded_record(
                record,
                object_id,
                chunk_id,
            )

            candidate = ResolvedStagedChunk(
                record=record,
                content_hash=staged_chunk.content_hash,
            )

            if resolved is None:
                resolved = candidate
                canonical_record_bytes = staged_chunk.record_bytes
                continue

            if (
                candidate.content_hash != resolved.content_hash
                or staged_chunk.record_bytes != canonical_record_bytes
            ):
                raise StagedChunkSourceConflictError(
                    "Registered staging sources contain conflicting "
                    f"metadata for chunk {chunk_id}"
                )

        if resolved is None:
            # Defensive: sources was non-empty, so this should not happen.
            raise StagedChunkMetadataResolutionError(
                f"Could not resolve chunk {chunk_id}"
            )

        return resolved

    @staticmethod
    def _validate_decoded_record(
        record,
        expected_object_id: str,
        expected_chunk_id: str,
    ) -> None:
        if record.object_id != expected_object_id:
            raise StagingIntegrityError(
                "Decoded staged record has an incorrect object_id"
            )

        if record.chunk_id != expected_chunk_id:
            raise StagingIntegrityError(
                "Decoded staged record has an incorrect chunk_id"
            )
