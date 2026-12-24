from typing import Protocol

from engram.client.models import ClientChunkIndexEntry


class ClientChunkIndexRepository(Protocol):
    """Persistence contract for the Client's Object-scoped Chunk dedup index."""

    def get(
        self,
        object_id: str,
        content_hash: bytes,
        plaintext_size: int,
    ) -> ClientChunkIndexEntry | None:
        """Return a reusable PENDING/COMMITTED entry, excluding INVALID entries."""
        ...

    def get_by_chunk_id(
        self,
        object_id: str,
        chunk_id: str,
    ) -> ClientChunkIndexEntry | None:
        ...

    def register_accepted(
        self,
        entry: ClientChunkIndexEntry,
    ) -> ClientChunkIndexEntry:
        """Idempotently register a Chunk only after ingestion acceptance."""
        ...

    def mark_committed(
        self,
        object_id: str,
        chunk_id: str,
        committed_at: int,
    ) -> None:
        ...

    def invalidate_by_version(
        self,
        object_id: str,
        version_id: str,
    ) -> None:
        """Make entries originating from a failed/cancelled Version non-reusable."""
        ...
