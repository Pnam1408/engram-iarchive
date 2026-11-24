from dataclasses import dataclass


from engram.metadata.logical.models import Version, VersionDelta
from .new_chunk import NewChunk



@dataclass(frozen=True, slots=True)
class LogicalUpdatePlan:
    """Logical Version result plus newly created chunks requiring physical storage."""


    version: Version
    delta: VersionDelta
    new_chunks: tuple[NewChunk, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.version, Version):
            raise TypeError("version must be a Version")
        if not isinstance(self.delta, VersionDelta):
            raise TypeError("delta must be a VersionDelta")
        if not isinstance(self.new_chunks, tuple):
            raise TypeError("new_chunks must be a tuple")
        for item in self.new_chunks:
            if not isinstance(item, NewChunk):
                raise TypeError("new_chunks must contain only NewChunk instances")

        if (self.version.object_id != self.delta.object_id
                or self.version.version_id != self.delta.version_id
                or self.version.sequence != self.delta.sequence):
            raise ValueError("Version and Delta identity/sequence must match")

        chunk_ids = [item.chunk_metadata.chunk_id for item in self.new_chunks]
        if len(chunk_ids) != len(set(chunk_ids)):
            raise ValueError("new_chunks contains duplicate chunk_id")
        added_chunk_ids = {ref.chunk_id for ref in self.delta.added_chunks}
        if not set(chunk_ids).issubset(added_chunk_ids):
            raise ValueError("every new physical Chunk must be referenced by Delta.added_chunks")
        if any(item.chunk_metadata.object_id != self.version.object_id for item in self.new_chunks):
            raise ValueError("new_chunks must belong to the Version Object")
