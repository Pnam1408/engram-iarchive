from dataclasses import dataclass

from ._validation import validate_non_empty_string, validate_uuid4


@dataclass(frozen=True, slots=True)
class PendingChunkPlacement:
    """Records one encrypted Chunk's accepted location in a Generation Buffer."""

    object_id: str
    chunk_id: str
    generation_id: str
    record_id: str
    record_hash: bytes
    record_length: int
    source_version_id: str
    created_at: int

    def __post_init__(self) -> None:
        validate_non_empty_string(self.object_id, "object_id")
        validate_uuid4(self.chunk_id, "chunk_id")
        validate_uuid4(self.generation_id, "generation_id")
        validate_uuid4(self.record_id, "record_id")
        validate_uuid4(self.source_version_id, "source_version_id")

        if not isinstance(self.record_hash, bytes):
            raise TypeError("record_hash must be bytes")
        if len(self.record_hash) != 32:
            raise ValueError("record_hash must contain exactly 32 bytes")

        if isinstance(self.record_length, bool) or not isinstance(self.record_length, int):
            raise TypeError("record_length must be an integer")
        if self.record_length <= 0:
            raise ValueError("record_length must be positive")

        if isinstance(self.created_at, bool) or not isinstance(self.created_at, int):
            raise TypeError("created_at must be an integer")
        if self.created_at < 0:
            raise ValueError("created_at must be non-negative")
