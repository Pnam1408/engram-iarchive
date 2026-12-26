from dataclasses import dataclass
from uuid import UUID


@dataclass(frozen=True, slots=True)
class EncryptedChunkCommitmentEntry:
    """Commitment input for one unique encrypted chunk."""

    object_id: str
    chunk_id: str
    content_hash: bytes
    record_hash: bytes

    def __post_init__(self) -> None:
        if type(self.object_id) is not str or not self.object_id:
            raise ValueError("object_id must be a non-empty string")

        if type(self.chunk_id) is not str:
            raise TypeError("chunk_id must be a UUID string")

        try:
            UUID(self.chunk_id)
        except ValueError as exc:
            raise ValueError("chunk_id must be a valid UUID") from exc

        if type(self.content_hash) is not bytes:
            raise TypeError("content_hash must be bytes")

        if len(self.content_hash) != 32:
            raise ValueError("content_hash must contain exactly 32 bytes")

        if type(self.record_hash) is not bytes:
            raise TypeError("record_hash must be bytes")

        if len(self.record_hash) != 32:
            raise ValueError("record_hash must contain exactly 32 bytes")
