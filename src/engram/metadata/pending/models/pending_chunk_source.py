from dataclasses import dataclass
from uuid import UUID


def _validate_non_empty_string(value: str, field: str) -> None:
    if not isinstance(value, str):
        raise TypeError(f"{field} must be a string")
    if not value.strip():
        raise ValueError(f"{field} must not be empty")


def _validate_uuid4(value: str, field: str) -> None:
    _validate_non_empty_string(value, field)

    try:
        parsed = UUID(value)
    except (ValueError, AttributeError, TypeError) as exc:
        raise ValueError(f"{field} must be a valid UUID") from exc

    if parsed.version != 4:
        raise ValueError(f"{field} must be a UUIDv4")


@dataclass(frozen=True, slots=True)
class PendingChunkSource:
    """Maps an Object-scoped Chunk to a pending submission staging source."""

    object_id: str
    chunk_id: str
    source_version_id: str

    def __post_init__(self) -> None:
        _validate_non_empty_string(self.object_id, "object_id")
        _validate_uuid4(self.chunk_id, "chunk_id")
        _validate_uuid4(self.source_version_id, "source_version_id")
