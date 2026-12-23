from __future__ import annotations

from ..staging.chunk_factory import ChunkMetadataFactory
from ..staging.resolver import StagedChunkMetadataResolver

from engram.metadata.database.batch import MetadataBatch
from engram.metadata.logical.models import Chunk
from engram.metadata.logical.repositories import (
    ChunkDedupIndexRepository,
    ChunkRepository,
)
from engram.metadata.physical.models import (
    Generation,
    GenerationStatus,
)
from engram.metadata.physical.services import (
    GenerationManifestService,
)


class ChunkMetadataPublicationError(RuntimeError):
    """Base error for Chunk metadata publication."""


class ChunkMetadataPublicationPreconditionError(ChunkMetadataPublicationError):
    """The Generation is not ready for publication."""


class ChunkMetadataPublicationIntegrityError(ChunkMetadataPublicationError):
    """Persisted metadata conflicts with the expected Chunk."""


class ChunkMetadataPublicationConflictError(ChunkMetadataPublicationError):
    """A dedup mapping points to another Chunk."""


class ChunkMetadataPublisher:
    """Publish logical Chunk metadata after Generation becomes AVAILABLE.

    Chunk records and their deduplication indexes are staged into one
    MetadataBatch and committed atomically.
    """

    def __init__(
        self,
        *,
        database,
        manifest_service: GenerationManifestService,
        staged_metadata_resolver: StagedChunkMetadataResolver,
        metadata_factory: ChunkMetadataFactory,
        chunk_repository: ChunkRepository,
        dedup_index_repository: ChunkDedupIndexRepository,
    ) -> None:
        dependencies = (
            ("database", database),
            ("manifest_service", manifest_service),
            ("staged_metadata_resolver", staged_metadata_resolver),
            ("metadata_factory", metadata_factory),
            ("chunk_repository", chunk_repository),
            ("dedup_index_repository", dedup_index_repository),
        )

        for name, dependency in dependencies:
            if dependency is None:
                raise TypeError(f"{name} is required")

        self._database = database
        self._manifests = manifest_service
        self._resolver = staged_metadata_resolver
        self._factory = metadata_factory
        self._chunks = chunk_repository
        self._dedup_indexes = dedup_index_repository

    def publish(self, generation: Generation) -> None:
        """Publish all logical Chunk metadata belonging to a Generation.

        The operation is idempotent. Existing records are accepted only
        when they exactly match the expected metadata.
        """
        self._validate_generation(generation)

        bundle = self._manifests.get_bundle(generation.generation_id)

        if bundle is None:
            raise ChunkMetadataPublicationIntegrityError(
                "AVAILABLE Generation has no registered Manifest"
            )

        if bundle.manifest.generation_id != generation.generation_id:
            raise ChunkMetadataPublicationIntegrityError(
                "Manifest belongs to another Generation"
            )

        expected_chunks = self._resolve_chunks(
            bundle.entries,
            created_at=generation.completed_at,
        )

        # Validate the complete publication before staging any writes.
        missing_chunks: list[Chunk] = []
        missing_indexes: list[Chunk] = []

        for chunk in expected_chunks:
            chunk_exists = self._chunks.get(
                chunk.object_id,
                chunk.chunk_id,
            )

            index_chunk_id = self._dedup_indexes.get(
                chunk.object_id,
                chunk.content_hash,
                chunk.plaintext_size,
            )

            self._validate_existing_chunk(
                expected=chunk,
                existing=chunk_exists,
            )

            self._validate_existing_index(
                expected=chunk,
                existing_chunk_id=index_chunk_id,
            )

            if chunk_exists is None:
                missing_chunks.append(chunk)

            if index_chunk_id is None:
                missing_indexes.append(chunk)

        if not missing_chunks and not missing_indexes:
            return

        batch = MetadataBatch(self._database)

        try:
            for chunk in missing_chunks:
                self._chunks.put(chunk, batch)

            for chunk in missing_indexes:
                self._dedup_indexes.put(
                    object_id=chunk.object_id,
                    content_hash=chunk.content_hash,
                    plaintext_size=chunk.plaintext_size,
                    chunk_id=chunk.chunk_id,
                    batch=batch,
                )

            batch.commit()

        except Exception:
            # Do not reuse a partially populated batch.
            # No commit means none of its staged writes become visible.
            raise

    def _resolve_chunks(
        self,
        entries,
        *,
        created_at: int,
    ) -> tuple[Chunk, ...]:
        chunks_by_key: dict[tuple[str, str], Chunk] = {}
        dedup_keys: dict[tuple[str, bytes, int], str] = {}

        for entry in entries:
            resolved = self._resolver.resolve(
                entry.object_id,
                entry.chunk_id,
            )

            chunk = self._factory.build(
                resolved,
                created_at=created_at,
            )

            chunk_key = (chunk.object_id, chunk.chunk_id)
            dedup_key = (
                chunk.object_id,
                chunk.content_hash,
                chunk.plaintext_size,
            )

            previous_chunk = chunks_by_key.get(chunk_key)

            if previous_chunk is not None:
                if previous_chunk != chunk:
                    raise ChunkMetadataPublicationIntegrityError(
                        "Manifest resolves the same Chunk ID to " "conflicting metadata"
                    )
                continue

            previous_chunk_id = dedup_keys.get(dedup_key)

            if previous_chunk_id is not None and previous_chunk_id != chunk.chunk_id:
                raise ChunkMetadataPublicationConflictError(
                    "Multiple Chunk IDs resolve to the same "
                    "Object/content deduplication key"
                )

            chunks_by_key[chunk_key] = chunk
            dedup_keys[dedup_key] = chunk.chunk_id

        return tuple(chunks_by_key.values())

    @staticmethod
    def _validate_generation(generation: Generation) -> None:
        if not isinstance(generation, Generation):
            raise TypeError("generation must be a Generation")

        if generation.status is not GenerationStatus.AVAILABLE:
            raise ChunkMetadataPublicationPreconditionError(
                "Chunk metadata can only be published for AVAILABLE Generation"
            )

        if generation.completed_at is None:
            raise ChunkMetadataPublicationPreconditionError(
                "AVAILABLE Generation is missing completed_at"
            )

    @staticmethod
    def _validate_existing_chunk(
        *,
        expected: Chunk,
        existing: Chunk | None,
    ) -> None:
        if existing is None:
            return

        if existing != expected:
            raise ChunkMetadataPublicationIntegrityError(
                "Existing Chunk metadata does not match staged metadata: "
                f"object_id={expected.object_id}, "
                f"chunk_id={expected.chunk_id}"
            )

    @staticmethod
    def _validate_existing_index(
        *,
        expected: Chunk,
        existing_chunk_id: str | None,
    ) -> None:
        if existing_chunk_id is None:
            return

        if existing_chunk_id != expected.chunk_id:
            raise ChunkMetadataPublicationConflictError(
                "Dedup index points to another Chunk: "
                f"object_id={expected.object_id}, "
                f"expected_chunk_id={expected.chunk_id}, "
                f"actual_chunk_id={existing_chunk_id}"
            )
