from dataclasses import dataclass

from engram.metadata.logical.models import ChunkRef, Version


@dataclass(frozen=True, slots=True)
class ClientPendingVersion:
    """An ingestion-accepted Version and its complete resulting ChunkRef view."""

    version: Version
    resulting_chunk_refs: tuple[ChunkRef, ...]
    accepted_at: int

    def __post_init__(self) -> None:
        if not isinstance(self.version, Version):
            raise TypeError("version must be a Version")
        if not isinstance(self.resulting_chunk_refs, tuple):
            raise TypeError("resulting_chunk_refs must be a tuple")
        for ref in self.resulting_chunk_refs:
            if not isinstance(ref, ChunkRef):
                raise TypeError("resulting_chunk_refs must contain only ChunkRef instances")

        if isinstance(self.accepted_at, bool) or not isinstance(self.accepted_at, int):
            raise TypeError("accepted_at must be an integer")
        if self.accepted_at < 0:
            raise ValueError("accepted_at must be non-negative")
        if self.accepted_at < self.version.created_at:
            raise ValueError("accepted_at must not be earlier than Version.created_at")

        ref_ids = [ref.chunk_ref_id for ref in self.resulting_chunk_refs]
        order_keys = [ref.order_key for ref in self.resulting_chunk_refs]
        if len(ref_ids) != len(set(ref_ids)):
            raise ValueError("resulting_chunk_refs contains duplicate chunk_ref_id")
        if len(order_keys) != len(set(order_keys)):
            raise ValueError("resulting_chunk_refs contains duplicate order_key")
        if order_keys != sorted(order_keys):
            raise ValueError("resulting_chunk_refs must be ordered by order_key")
