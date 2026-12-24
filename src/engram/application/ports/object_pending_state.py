"""Public lifecycle snapshot for an Object's admitted pending Versions."""

from __future__ import annotations
from dataclasses import dataclass
from engram.application.models.pending_version import CiphertextStatus, PendingCommitStatus, PendingStorageStatus


@dataclass(frozen=True, slots=True)
class PendingVersionStatusEntry:
    version_id: str
    sequence: int
    parent_version_id: str | None
    admitted_at: int
    ciphertext_status: CiphertextStatus
    storage_status: PendingStorageStatus
    commit_status: PendingCommitStatus

    def __post_init__(self) -> None:
        if not isinstance(self.version_id, str) or not self.version_id.strip():
            raise ValueError("version_id must be a non-empty string")
        if isinstance(self.sequence, bool) or not isinstance(self.sequence, int):
            raise TypeError("sequence must be an integer")
        if self.sequence < 1:
            raise ValueError("sequence must be >= 1")
        if self.parent_version_id is not None and (not isinstance(self.parent_version_id, str) or not self.parent_version_id.strip()):
            raise ValueError("parent_version_id must be a non-empty string or None")
        if isinstance(self.admitted_at, bool) or not isinstance(self.admitted_at, int):
            raise TypeError("admitted_at must be an integer")
        if self.admitted_at < 0:
            raise ValueError("admitted_at must be non-negative")
        if not isinstance(self.ciphertext_status, CiphertextStatus):
            raise TypeError("ciphertext_status must be a CiphertextStatus")
        if not isinstance(self.storage_status, PendingStorageStatus):
            raise TypeError("storage_status must be a PendingStorageStatus")
        if not isinstance(self.commit_status, PendingCommitStatus):
            raise TypeError("commit_status must be a PendingCommitStatus")


@dataclass(frozen=True, slots=True)
class ObjectPendingState:
    object_id: str
    committed_head_version_id: str | None
    committed_head_sequence: int
    pending_head_version_id: str | None
    pending_head_sequence: int
    pending_versions: tuple[PendingVersionStatusEntry, ...]
    observed_at: int

    def __post_init__(self) -> None:
        if not isinstance(self.object_id, str) or not self.object_id.strip():
            raise ValueError("object_id must be a non-empty string")
        for field_name in ("committed_head_sequence", "pending_head_sequence", "observed_at"):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{field_name} must be an integer")
            if value < 0:
                raise ValueError(f"{field_name} must be non-negative")
        if (self.committed_head_sequence == 0) != (self.committed_head_version_id is None):
            raise ValueError("committed head ID and sequence are inconsistent")
        if (self.pending_head_sequence == 0) != (self.pending_head_version_id is None):
            raise ValueError("pending head ID and sequence are inconsistent")
        if not isinstance(self.pending_versions, tuple):
            raise TypeError("pending_versions must be a tuple")
        if any(not isinstance(item, PendingVersionStatusEntry) for item in self.pending_versions):
            raise TypeError("pending_versions must contain PendingVersionStatusEntry")
        sequences = [item.sequence for item in self.pending_versions]
        if sequences != sorted(set(sequences)):
            raise ValueError("pending_versions must have unique ascending sequences")
        active = [item for item in self.pending_versions if item.commit_status is PendingCommitStatus.PENDING]
        if active:
            if active[-1].version_id != self.pending_head_version_id or active[-1].sequence != self.pending_head_sequence:
                raise ValueError("pending head must reference the highest active pending Version")
            expected = list(range(self.committed_head_sequence + 1, self.pending_head_sequence + 1))
            if [item.sequence for item in active] != expected:
                raise ValueError("active pending Versions must be contiguous after committed head")
        elif self.pending_head_version_id is not None:
            raise ValueError("pending head cannot exist without active pending Versions")
