from dataclasses import dataclass
from ._validation import validate_non_empty_string, validate_uuid4


@dataclass(frozen=True, slots=True)
class PendingChunkSource:
    """Maps an Object-scoped Chunk to a pending submission staging source."""

    object_id: str
    chunk_id: str
    source_version_id: str

    def __post_init__(self) -> None:
        validate_non_empty_string(self.object_id, "object_id")
        validate_uuid4(self.chunk_id, "chunk_id")
        validate_uuid4(self.source_version_id, "source_version_id")
