from collections.abc import Callable, Iterable
from typing import Protocol

from engram.metadata.database import MetadataBatch
from engram.metadata.pending.models import PendingChunkSource


class PendingChunkSourceRepositoryPort(Protocol):
    def put(
        self,
        source: PendingChunkSource,
        batch: MetadataBatch,
    ) -> None: ...

    def list_sources(
        self,
        object_id: str,
        chunk_id: str,
    ) -> tuple[PendingChunkSource, ...]: ...

    def list_by_source(
        self,
        object_id: str,
        source_version_id: str,
    ) -> tuple[PendingChunkSource, ...]: ...

    def delete_by_source(
        self,
        object_id: str,
        source_version_id: str,
        batch: MetadataBatch,
    ) -> None: ...


class PendingChunkRegistry:
    """Manage metadata relationships for durably staged pending chunks."""

    def __init__(
        self,
        repository: PendingChunkSourceRepositoryPort,
        batch_factory: Callable[[], MetadataBatch],
    ) -> None:
        if repository is None:
            raise TypeError("repository is required")
        if not callable(batch_factory):
            raise TypeError("batch_factory must be callable")

        self._repository = repository
        self._batch_factory = batch_factory

    @staticmethod
    def _validate_non_empty_string(value: str, field: str) -> None:
        if not isinstance(value, str):
            raise TypeError(f"{field} must be a string")
        if not value.strip():
            raise ValueError(f"{field} must not be empty")

    def register_submission(
        self,
        object_id: str,
        source_version_id: str,
        chunk_ids: Iterable[str],
    ) -> tuple[PendingChunkSource, ...]:
        """Register chunks uploaded and durably staged by a submission.

        The caller is responsible for verifying the encrypted-chunk
        commitment and finalizing staging before calling this method.
        """
        self._validate_non_empty_string(object_id, "object_id")
        self._validate_non_empty_string(
            source_version_id,
            "source_version_id",
        )

        if isinstance(chunk_ids, (str, bytes)):
            raise TypeError("chunk_ids must be an iterable of chunk IDs")

        try:
            unique_chunk_ids = set(chunk_ids)
        except TypeError as exc:
            raise TypeError("chunk_ids must contain hashable values") from exc

        for chunk_id in unique_chunk_ids:
            self._validate_non_empty_string(chunk_id, "chunk_id")

        sources = tuple(
            PendingChunkSource(
                object_id=object_id,
                chunk_id=chunk_id,
                source_version_id=source_version_id,
            )
            for chunk_id in sorted(unique_chunk_ids)
        )

        if not sources:
            return ()

        batch = self._batch_factory()

        for source in sources:
            self._repository.put(source, batch)

        batch.commit()
        return sources

    def find_sources(
        self,
        object_id: str,
        chunk_id: str,
    ) -> tuple[PendingChunkSource, ...]:
        """Find all registered sources for an Object-scoped chunk."""
        self._validate_non_empty_string(object_id, "object_id")
        self._validate_non_empty_string(chunk_id, "chunk_id")

        return self._repository.list_sources(object_id, chunk_id)

    def list_by_source(
        self,
        object_id: str,
        source_version_id: str,
    ) -> tuple[PendingChunkSource, ...]:
        """List all chunks uploaded by one pending submission."""
        self._validate_non_empty_string(object_id, "object_id")
        self._validate_non_empty_string(
            source_version_id,
            "source_version_id",
        )

        return self._repository.list_by_source(
            object_id,
            source_version_id,
        )

    def stage_unregister_submission(
        self,
        object_id: str,
        source_version_id: str,
        batch: MetadataBatch,
    ) -> int:
        """Stage removal of one submission's pending-source indexes.

        This variant lets failure lifecycle metadata and registry cleanup share
        one MetadataDB batch. It deliberately does not delete immutable staging
        files or physical Generation records.
        """
        self._validate_non_empty_string(object_id, "object_id")
        self._validate_non_empty_string(source_version_id, "source_version_id")
        if batch is None:
            raise TypeError("batch is required")
        existing = self._repository.list_by_source(object_id, source_version_id)
        if existing:
            self._repository.delete_by_source(object_id, source_version_id, batch)
        return len(existing)

    def unregister_submission(
        self,
        object_id: str,
        source_version_id: str,
    ) -> int:
        """Remove registry entries without deleting staged record files."""
        self._validate_non_empty_string(object_id, "object_id")
        self._validate_non_empty_string(
            source_version_id,
            "source_version_id",
        )

        existing = self._repository.list_by_source(
            object_id,
            source_version_id,
        )

        if not existing:
            return 0

        batch = self._batch_factory()

        self._repository.delete_by_source(
            object_id,
            source_version_id,
            batch,
        )

        batch.commit()
        return len(existing)
