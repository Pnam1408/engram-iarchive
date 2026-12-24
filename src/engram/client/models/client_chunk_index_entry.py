from dataclasses import dataclass
from enum import Enum
from uuid import UUID


class ClientChunkStatus(str, Enum):
    """Client-side reusability state for a known Object-scoped Chunk."""

    PENDING = "pending"
    COMMITTED = "committed"
    INVALID = "invalid"


def _validate_uuid(value: str, field_name: str) -> None:
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string")
    try:
        parsed = UUID(value)
    except (ValueError, AttributeError, TypeError) as exc:
        raise ValueError(f"{field_name} must be a valid UUID") from exc
    if parsed.version != 4:
        raise ValueError(f"{field_name} must be a UUIDv4")


def _validate_timestamp(value: int, field_name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field_name} must be an integer")
    if value < 0:
        raise ValueError(f"{field_name} must be non-negative")


@dataclass(frozen=True, slots=True)
class ClientChunkIndexEntry:
    """Object-scoped plaintext identity and lifecycle metadata for a Chunk.

    Ciphertext is deliberately not stored here. It belongs to the prepared
    submission/staging layer, while this entry only supports dedup lookup.
    """

    object_id: str
    chunk_id: str
    content_hash: bytes
    plaintext_size: int
    origin_version_id: str
    status: ClientChunkStatus
    created_at: int
    accepted_at: int | None = None
    committed_at: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.object_id, str):
            raise TypeError("object_id must be a string")
        if not self.object_id:
            raise ValueError("object_id must not be empty")

        _validate_uuid(self.chunk_id, "chunk_id")
        _validate_uuid(self.origin_version_id, "origin_version_id")

        if not isinstance(self.content_hash, bytes):
            raise TypeError("content_hash must be bytes")
        if len(self.content_hash) != 32:
            raise ValueError("content_hash must contain exactly 32 bytes")

        if isinstance(self.plaintext_size, bool) or not isinstance(self.plaintext_size, int):
            raise TypeError("plaintext_size must be an integer")
        if self.plaintext_size <= 0:
            raise ValueError("plaintext_size must be positive")

        if not isinstance(self.status, ClientChunkStatus):
            raise TypeError("status must be a ClientChunkStatus")

        _validate_timestamp(self.created_at, "created_at")
        if self.accepted_at is not None:
            _validate_timestamp(self.accepted_at, "accepted_at")
        if self.committed_at is not None:
            _validate_timestamp(self.committed_at, "committed_at")

        if self.accepted_at is None:
            raise ValueError("Client Chunk index entries require accepted_at")
        if self.status is ClientChunkStatus.COMMITTED:
            if self.accepted_at is None or self.committed_at is None:
                raise ValueError("COMMITTED Chunk requires accepted_at and committed_at")
        if self.accepted_at is not None and self.accepted_at < self.created_at:
            raise ValueError("accepted_at must not be earlier than created_at")
        if self.committed_at is not None:
            if self.accepted_at is None:
                raise ValueError("committed_at requires accepted_at")
            if self.committed_at < self.accepted_at:
                raise ValueError("committed_at must not be earlier than accepted_at")
