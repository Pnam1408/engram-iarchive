"""Application-to-Client recovery contracts."""

from __future__ import annotations
from dataclasses import dataclass
from engram.application.models.pending_version import CiphertextStatus, PendingCommitStatus, PendingStorageStatus
from engram.metadata.logical.models import Version, VersionDelta
from .models import ObjectUpdateContext
from .object_pending_state import ObjectPendingState


@dataclass(frozen=True, slots=True)
class PendingVersionRecoveryEntry:
    version: Version
    delta: VersionDelta
    admitted_at: int
    ciphertext_status: CiphertextStatus
    storage_status: PendingStorageStatus
    commit_status: PendingCommitStatus

    def __post_init__(self) -> None:
        if not isinstance(self.version, Version):
            raise TypeError("version must be a Version")
        if not isinstance(self.delta, VersionDelta):
            raise TypeError("delta must be a VersionDelta")
        if (self.version.object_id, self.version.version_id, self.version.sequence) != (
            self.delta.object_id, self.delta.version_id, self.delta.sequence
        ):
            raise ValueError("Version and Delta identity/sequence must match")
        if isinstance(self.admitted_at, bool) or not isinstance(self.admitted_at, int) or self.admitted_at < 0:
            raise ValueError("admitted_at must be a non-negative integer")
        if not isinstance(self.ciphertext_status, CiphertextStatus):
            raise TypeError("ciphertext_status must be a CiphertextStatus")
        if not isinstance(self.storage_status, PendingStorageStatus):
            raise TypeError("storage_status must be a PendingStorageStatus")
        if self.commit_status is not PendingCommitStatus.PENDING:
            raise ValueError("recovery entries must represent active pending Versions")


@dataclass(frozen=True, slots=True)
class RecoverablePendingChunk:
    object_id: str
    chunk_id: str
    content_hash: bytes
    plaintext_size: int
    origin_version_id: str

    def __post_init__(self) -> None:
        for field_name in ("object_id", "chunk_id", "origin_version_id"):
            value = getattr(self, field_name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{field_name} must be a non-empty string")
        if not isinstance(self.content_hash, bytes) or len(self.content_hash) != 32:
            raise ValueError("content_hash must be a 32-byte SHA-256 digest")
        if isinstance(self.plaintext_size, bool) or not isinstance(self.plaintext_size, int):
            raise TypeError("plaintext_size must be an integer")
        if self.plaintext_size <= 0:
            raise ValueError("plaintext_size must be positive")


@dataclass(frozen=True, slots=True)
class ObjectRecoveryContext:
    committed_context: ObjectUpdateContext
    pending_state: ObjectPendingState
    pending_versions: tuple[PendingVersionRecoveryEntry, ...]
    recoverable_chunks: tuple[RecoverablePendingChunk, ...]
    observed_at: int

    def __post_init__(self) -> None:
        if not isinstance(self.committed_context, ObjectUpdateContext):
            raise TypeError("committed_context must be an ObjectUpdateContext")
        if not isinstance(self.pending_state, ObjectPendingState):
            raise TypeError("pending_state must be an ObjectPendingState")
        if self.committed_context.object_id != self.pending_state.object_id:
            raise ValueError("committed and pending contexts must reference the same Object")
        if not isinstance(self.pending_versions, tuple) or any(
            not isinstance(item, PendingVersionRecoveryEntry) for item in self.pending_versions
        ):
            raise TypeError("pending_versions must contain PendingVersionRecoveryEntry instances")
        if not isinstance(self.recoverable_chunks, tuple) or any(
            not isinstance(item, RecoverablePendingChunk) for item in self.recoverable_chunks
        ):
            raise TypeError("recoverable_chunks must contain RecoverablePendingChunk instances")
        expected_ids = [item.version.version_id for item in self.pending_versions]
        active_ids = [item.version_id for item in self.pending_state.pending_versions
                      if item.commit_status is PendingCommitStatus.PENDING]
        if expected_ids != active_ids:
            raise ValueError("recovery entries must match the active pending-version chain")
        if isinstance(self.observed_at, bool) or not isinstance(self.observed_at, int) or self.observed_at < 0:
            raise ValueError("observed_at must be a non-negative integer")
