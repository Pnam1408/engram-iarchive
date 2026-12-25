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
        """Return reusable PENDING/COMMITTED entries, never INVALID entries.

        INVALID and COMMITTED are terminal lifecycle states: no method may
        transition either one back to PENDING or transition INVALID to COMMITTED.
        Conflicting immutable identity metadata for an
        existing (object_id, chunk_id) must raise an implementation error rather
        than silently overwrite the existing record.
        """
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
        """Idempotently register a Chunk only after ingestion acceptance.

        Must not resurrect an existing INVALID entry. Re-registering an existing
        non-INVALID Chunk is allowed only when immutable identity metadata agrees.
        """
        ...

    def mark_committed(
        self,
        object_id: str,
        chunk_id: str,
        committed_at: int,
    ) -> None:
        ...

    def mark_committed_by_version(
        self,
        object_id: str,
        version_id: str,
        committed_at: int,
    ) -> None:
        """Mark every indexed Chunk originating from a committed Version.

        This must be idempotent and must not change INVALID entries back to
        COMMITTED. ``committed_at`` is the first-observed commit timestamp
        available to the Client during reconciliation.
        """
        ...

    def invalidate_by_version(
        self,
        object_id: str,
        version_id: str,
    ) -> None:
        """Make entries originating from a failed/cancelled Version non-reusable.

        INVALID is terminal and must remain excluded from all lookup methods.
        COMMITTED entries are not revoked by a stale invalidation replay.
        """
        ...
