from dataclasses import dataclass

from .client_chunk_index_entry import ClientChunkIndexEntry, ClientChunkStatus
from .client_object_state import ClientObjectState


@dataclass(frozen=True, slots=True)
class ClientReconciliationPlan:
    """Fully validated local state reconstructed from an Application snapshot."""

    object_state: ClientObjectState
    pending_chunk_entries: tuple[ClientChunkIndexEntry, ...]
    committed_version_ids: tuple[str, ...]
    invalidated_version_ids: tuple[str, ...]
    observed_at: int

    def __post_init__(self) -> None:
        if not isinstance(self.object_state, ClientObjectState):
            raise TypeError("object_state must be a ClientObjectState")
        if not isinstance(self.pending_chunk_entries, tuple):
            raise TypeError("pending_chunk_entries must be a tuple")
        if any(
            not isinstance(entry, ClientChunkIndexEntry)
            for entry in self.pending_chunk_entries
        ):
            raise TypeError(
                "pending_chunk_entries must contain ClientChunkIndexEntry instances"
            )
        if not isinstance(self.committed_version_ids, tuple):
            raise TypeError("committed_version_ids must be a tuple")
        if not isinstance(self.invalidated_version_ids, tuple):
            raise TypeError("invalidated_version_ids must be a tuple")
        for field_name, values in (
            ("committed_version_ids", self.committed_version_ids),
            ("invalidated_version_ids", self.invalidated_version_ids),
        ):
            if any(not isinstance(value, str) or not value.strip() for value in values):
                raise ValueError(f"{field_name} must contain non-empty strings")
            if len(values) != len(set(values)):
                raise ValueError(f"{field_name} must not contain duplicates")
        if set(self.committed_version_ids) & set(self.invalidated_version_ids):
            raise ValueError("a Version cannot be both committed and invalidated")
        if isinstance(self.observed_at, bool) or not isinstance(self.observed_at, int):
            raise TypeError("observed_at must be an integer")
        if self.observed_at < 0:
            raise ValueError("observed_at must be non-negative")

        entry_ids = [entry.chunk_id for entry in self.pending_chunk_entries]
        if len(entry_ids) != len(set(entry_ids)):
            raise ValueError("pending_chunk_entries contains duplicate ChunkIDs")
        if any(entry.object_id != self.object_state.object_id for entry in self.pending_chunk_entries):
            raise ValueError("pending Chunk entry belongs to another Object")
        if any(entry.status is not ClientChunkStatus.PENDING for entry in self.pending_chunk_entries):
            raise ValueError("pending_chunk_entries must all have PENDING status")
