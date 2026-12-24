from dataclasses import dataclass

from engram.metadata.logical.models._validation import (
    validate_non_negative_integer,
    validate_positive_integer,
    validate_uuid,
)


@dataclass(frozen=True, slots=True)
class ResolvedChunkOccurrence:
    """One occurrence in the chunked input, resolved to a logical ChunkID.

    ``source_index`` and ``source_offset`` refer to the chunking result for this
    update's input. They are not logical ordering keys in the Object.
    """

    chunk_id: str
    source_index: int
    source_offset: int
    plaintext_size: int

    def __post_init__(self) -> None:
        validate_uuid(self.chunk_id, "chunk_id")
        validate_non_negative_integer(self.source_index, "source_index")
        validate_non_negative_integer(self.source_offset, "source_offset")
        validate_positive_integer(self.plaintext_size, "plaintext_size")
