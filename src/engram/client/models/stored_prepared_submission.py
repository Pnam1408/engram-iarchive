"""Persisted lifecycle metadata paired with an immutable prepared payload."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from .prepared_submission_rejection_stage import PreparedSubmissionRejectionStage
from .prepared_submission_status import PreparedSubmissionStatus

if TYPE_CHECKING:
    from engram.application.ports.models import EncryptedChunkSubmissionReceipt

from .prepared_client_submission import PreparedClientSubmission


def _validate_timestamp(value: int, field_name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field_name} must be an integer")
    if value < 0:
        raise ValueError(f"{field_name} must be non-negative")


@dataclass(frozen=True, slots=True)
class StoredPreparedSubmission:
    """A prepared payload and its durable, revisioned workflow checkpoint.

    The encrypted payload is immutable after creation. Only lifecycle metadata
    (status, receipt/rejection information, timestamps and revision) changes.
    """

    prepared: PreparedClientSubmission
    status: PreparedSubmissionStatus
    revision: int
    created_at: int
    updated_at: int
    receipt: EncryptedChunkSubmissionReceipt | None = None
    rejection_stage: PreparedSubmissionRejectionStage | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.prepared, PreparedClientSubmission):
            raise TypeError("prepared must be a PreparedClientSubmission")
        if not isinstance(self.status, PreparedSubmissionStatus):
            raise TypeError("status must be a PreparedSubmissionStatus")
        if isinstance(self.revision, bool) or not isinstance(self.revision, int):
            raise TypeError("revision must be an integer")
        if self.revision < 0:
            raise ValueError("revision must be non-negative")

        _validate_timestamp(self.created_at, "created_at")
        _validate_timestamp(self.updated_at, "updated_at")
        if self.updated_at < self.created_at:
            raise ValueError("updated_at must not be earlier than created_at")
        if self.created_at < self.prepared.candidate.version.created_at:
            raise ValueError("created_at must not be earlier than Version.created_at")

        if self.receipt is not None:
            from engram.application.ports.models import EncryptedChunkSubmissionReceipt

            if not isinstance(self.receipt, EncryptedChunkSubmissionReceipt):
                raise TypeError(
                    "receipt must be an EncryptedChunkSubmissionReceipt or None"
                )
            if self.receipt.version_id != self.version_id:
                raise ValueError("receipt version_id must match prepared Version")

        if self.rejection_stage is not None and not isinstance(
            self.rejection_stage, PreparedSubmissionRejectionStage
        ):
            raise TypeError(
                "rejection_stage must be a PreparedSubmissionRejectionStage or None"
            )

        if self.status in {
            PreparedSubmissionStatus.SUBMITTED,
            PreparedSubmissionStatus.RECONCILED,
        }:
            if self.receipt is None:
                raise ValueError(f"{self.status.value} status requires a receipt")
        elif self.receipt is not None:
            raise ValueError(
                "receipt is only valid for SUBMITTED or RECONCILED submissions"
            )

        if self.status is PreparedSubmissionStatus.REJECTED:
            if self.rejection_stage is None:
                raise ValueError("REJECTED status requires rejection_stage")
        elif self.rejection_stage is not None:
            raise ValueError("rejection_stage is only valid for REJECTED submissions")

    @property
    def object_id(self) -> str:
        return self.prepared.candidate.version.object_id

    @property
    def version_id(self) -> str:
        return self.prepared.version_id
