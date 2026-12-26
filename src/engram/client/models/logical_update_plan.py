from dataclasses import dataclass

from engram.metadata.logical.models import ChunkRef, Version, VersionDelta
from engram.metadata.logical.services import DeltaApplier

from .chunk_resolution_result import ChunkResolutionResult
from .update_request import UpdateStrategyType


@dataclass(frozen=True, slots=True)
class LogicalUpdatePlan:
    """Complete logical result of planning one client Object update."""

    version: Version
    delta: VersionDelta
    previous_chunk_refs: tuple[ChunkRef, ...]
    resulting_chunk_refs: tuple[ChunkRef, ...]
    chunk_resolution: ChunkResolutionResult
    strategy: UpdateStrategyType

    def __post_init__(self) -> None:
        if not isinstance(self.version, Version):
            raise TypeError("version must be a Version")
        if not isinstance(self.delta, VersionDelta):
            raise TypeError("delta must be a VersionDelta")
        if not isinstance(self.chunk_resolution, ChunkResolutionResult):
            raise TypeError("chunk_resolution must be a ChunkResolutionResult")
        if not isinstance(self.strategy, UpdateStrategyType):
            raise TypeError("strategy must be an UpdateStrategyType")
        for name, refs in (("previous_chunk_refs", self.previous_chunk_refs),
                           ("resulting_chunk_refs", self.resulting_chunk_refs)):
            if not isinstance(refs, tuple):
                raise TypeError(f"{name} must be a tuple")
            if any(not isinstance(ref, ChunkRef) for ref in refs):
                raise TypeError(f"{name} must contain only ChunkRef instances")

        if (self.version.object_id != self.delta.object_id
                or self.version.version_id != self.delta.version_id
                or self.version.sequence != self.delta.sequence):
            raise ValueError("Version and Delta identity/sequence must match")

        applied = DeltaApplier().apply(self.previous_chunk_refs, self.delta)
        if applied != self.resulting_chunk_refs:
            raise ValueError("Delta does not produce resulting_chunk_refs")

        new_chunks = self.chunk_resolution.new_chunks
        new_chunk_ids = [item.chunk_metadata.chunk_id for item in new_chunks]
        if len(new_chunk_ids) != len(set(new_chunk_ids)):
            raise ValueError("new_chunks contains duplicate chunk_id")
        added_chunk_ids = {ref.chunk_id for ref in self.delta.added_chunks}
        if not set(new_chunk_ids).issubset(added_chunk_ids):
            raise ValueError("every new physical Chunk must be referenced by Delta.added_chunks")
        if any(item.chunk_metadata.object_id != self.version.object_id for item in new_chunks):
            raise ValueError("new_chunks must belong to the Version Object")

    @property
    def new_chunks(self):
        return self.chunk_resolution.new_chunks
