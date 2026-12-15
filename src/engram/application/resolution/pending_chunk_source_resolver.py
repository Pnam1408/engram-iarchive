from engram.application.registry import PendingChunkRegistry
from engram.application.staging import SubmissionStagingService


class PendingChunkSourceResolver:
    """Check whether a chunk is available in pending submission staging."""

    def __init__(
        self,
        registry: PendingChunkRegistry,
        staging_service: SubmissionStagingService,
    ) -> None:
        if registry is None:
            raise TypeError("registry is required")

        if staging_service is None:
            raise TypeError("staging_service is required")

        self._registry = registry
        self._staging = staging_service

    def is_available(
        self,
        object_id: str,
        chunk_id: str,
    ) -> bool:
        """Return whether at least one registered staging source is valid."""

        sources = self._registry.find_sources(
            object_id,
            chunk_id,
        )

        for source in sources:
            record = self._staging.read_verified_record(
                object_id=source.object_id,
                version_id=source.source_version_id,
                chunk_id=source.chunk_id,
            )

            if record is not None:
                return True

        return False
