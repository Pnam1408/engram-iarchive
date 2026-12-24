from dataclasses import dataclass
from enum import Enum

from engram.metadata.logical.models import Version, VersionDelta
from engram.contract.storage_submission import StorageSubmission


class CiphertextStatus(str, Enum):
    NOT_RECEIVED = "not_received"
    RECEIVING = "receiving"
    VERIFIED = "verified"
    INVALID = "invalid"


class PendingStorageStatus(str, Enum):
    NOT_STARTED = "not_started"
    IN_PROGRESS = "in_progress"
    READY = "ready"
    UNRECOVERABLE = "unrecoverable"


class PendingCommitStatus(str, Enum):
    PENDING = "pending"
    COMMITTED = "committed"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass(frozen=True, slots=True)
class PendingVersion:
    """Durable candidate aggregate; it is not yet a committed logical Version."""

    version: Version
    delta: VersionDelta
    storage_submission: StorageSubmission
    admitted_at: int
    ciphertext_status: CiphertextStatus = CiphertextStatus.NOT_RECEIVED
    storage_status: PendingStorageStatus = PendingStorageStatus.NOT_STARTED
    commit_status: PendingCommitStatus = PendingCommitStatus.PENDING

    def __post_init__(self) -> None:
        if not isinstance(self.version, Version):
            raise TypeError("version must be a Version")
        if not isinstance(self.delta, VersionDelta):
            raise TypeError("delta must be a VersionDelta")
        if not isinstance(self.storage_submission, StorageSubmission):
            raise TypeError("storage_submission must be a StorageSubmission")

        identity = (
            self.version.object_id,
            self.version.version_id,
            self.version.sequence,
        )
        delta_identity = (
            self.delta.object_id,
            self.delta.version_id,
            self.delta.sequence,
        )
        if identity != delta_identity:
            raise ValueError("Version and Delta identity/sequence must match")
        if self.storage_submission.version_id != self.version.version_id:
            raise ValueError("StorageSubmission version_id must match Version")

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
