from dataclasses import dataclass

from engram.metadata.logical.models import Version, VersionDelta

from .chunk_resolution_result import ChunkResolutionResult


@dataclass(frozen=True, slots=True)
class LogicalUpdatePlan:
    """Logical Version result plus the resolved input chunk sequence."""

    version: Version
    delta: VersionDelta
    chunk_resolution: ChunkResolutionResult

    def __post_init__(self) -> None:
        if not isinstance(self.version, Version):
            raise TypeError("version must be a Version")
        if not isinstance(self.delta, VersionDelta):
            raise TypeError("delta must be a VersionDelta")
        if not isinstance(self.chunk_resolution, ChunkResolutionResult):
            raise TypeError("chunk_resolution must be a ChunkResolutionResult")

        if (
            self.version.object_id != self.delta.object_id
            or self.version.version_id != self.delta.version_id
            or self.version.sequence != self.delta.sequence
        ):
            raise ValueError("Version and Delta identity/sequence must match")

        new_chunks = self.chunk_resolution.new_chunks
        chunk_ids = [item.chunk_metadata.chunk_id for item in new_chunks]
        if len(chunk_ids) != len(set(chunk_ids)):
            raise ValueError("new_chunks contains duplicate chunk_id")

        added_chunk_ids = {ref.chunk_id for ref in self.delta.added_chunks}
        if not set(chunk_ids).issubset(added_chunk_ids):
            raise ValueError(
                "every new physical Chunk must be referenced by Delta.added_chunks"
            )

        if any(
            item.chunk_metadata.object_id != self.version.object_id
            for item in new_chunks
        ):
            raise ValueError("new_chunks must belong to the Version Object")

    @property
    def new_chunks(self):
        """Compatibility accessor for callers that only need physical additions."""
        return self.chunk_resolution.new_chunks
