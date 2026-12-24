from dataclasses import dataclass

from .new_chunk import NewChunk
from .resolved_chunk_occurrence import ResolvedChunkOccurrence


@dataclass(frozen=True, slots=True)
class ChunkResolutionResult:
    """Ordered chunk occurrences and the unique plaintext chunks newly created.

    Occurrences describe the complete chunking result, including repeated
    references to an existing or newly-created ChunkID. ``new_chunks`` contains
    each newly-created physical chunk exactly once.
    """

    occurrences: tuple[ResolvedChunkOccurrence, ...]
    new_chunks: tuple[NewChunk, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.occurrences, tuple):
            raise TypeError("occurrences must be a tuple")
        if not isinstance(self.new_chunks, tuple):
            raise TypeError("new_chunks must be a tuple")

        for occurrence in self.occurrences:
            if not isinstance(occurrence, ResolvedChunkOccurrence):
                raise TypeError(
                    "occurrences must contain only ResolvedChunkOccurrence instances"
                )
        for item in self.new_chunks:
            if not isinstance(item, NewChunk):
                raise TypeError("new_chunks must contain only NewChunk instances")

        indices = [item.source_index for item in self.occurrences]
        if len(indices) != len(set(indices)):
            raise ValueError("occurrences contains duplicate source_index")
        if indices != sorted(indices):
            raise ValueError("occurrences must be ordered by source_index")

        expected_offset = 0
        for occurrence in self.occurrences:
            if occurrence.source_offset != expected_offset:
                raise ValueError(
                    "occurrences must describe contiguous, non-overlapping source ranges"
                )
            expected_offset += occurrence.plaintext_size

        new_chunk_ids = [item.chunk_metadata.chunk_id for item in self.new_chunks]
        if len(new_chunk_ids) != len(set(new_chunk_ids)):
            raise ValueError("new_chunks contains duplicate chunk_id")

        occurrence_by_chunk_id: dict[str, list[ResolvedChunkOccurrence]] = {}
        for occurrence in self.occurrences:
            occurrence_by_chunk_id.setdefault(occurrence.chunk_id, []).append(occurrence)

        for item in self.new_chunks:
            metadata = item.chunk_metadata
            matching_occurrences = occurrence_by_chunk_id.get(metadata.chunk_id)
            if not matching_occurrences:
                raise ValueError(
                    "every new physical Chunk must be referenced by an occurrence"
                )

            processing_chunk = item.plaintext_chunk
            if not any(
                occurrence.source_index == processing_chunk.index
                and occurrence.source_offset == processing_chunk.offset
                and occurrence.plaintext_size == processing_chunk.size
                for occurrence in matching_occurrences
            ):
                raise ValueError(
                    "a NewChunk must match at least one occurrence's source range"
                )

    @property
    def occurrence_count(self) -> int:
        return len(self.occurrences)

    @property
    def unique_chunk_ids(self) -> frozenset[str]:
        return frozenset(item.chunk_id for item in self.occurrences)

    @property
    def reused_chunk_ids(self) -> frozenset[str]:
        new_ids = {item.chunk_metadata.chunk_id for item in self.new_chunks}
        return self.unique_chunk_ids - new_ids
