"""Immutable decision returned by the submission failure classifier."""

from dataclasses import dataclass

from .prepared_submission_rejection_stage import PreparedSubmissionRejectionStage
from .submission_failure_kind import SubmissionFailureKind


@dataclass(frozen=True, slots=True)
class SubmissionFailureClassification:
    kind: SubmissionFailureKind
    error_code: str
    retryable: bool
    rejection_stage: PreparedSubmissionRejectionStage | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.kind, SubmissionFailureKind):
            raise TypeError("kind must be a SubmissionFailureKind")
        if not isinstance(self.error_code, str) or not self.error_code.strip():
            raise ValueError("error_code must be a non-empty string")
        if not isinstance(self.retryable, bool):
            raise TypeError("retryable must be a bool")
        if self.rejection_stage is not None and not isinstance(
            self.rejection_stage, PreparedSubmissionRejectionStage
        ):
            raise TypeError(
                "rejection_stage must be a PreparedSubmissionRejectionStage or None"
            )

        if self.kind is SubmissionFailureKind.DEFINITIVE_REJECTION:
            if self.rejection_stage is None:
                raise ValueError("definitive rejection requires rejection_stage")
            if self.retryable:
                raise ValueError("definitive rejection cannot be retryable")
        elif self.rejection_stage is not None:
            raise ValueError("only definitive rejection may specify rejection_stage")

        if self.kind is SubmissionFailureKind.TRANSIENT and not self.retryable:
            raise ValueError("transient failures must be retryable")
        if self.kind is not SubmissionFailureKind.TRANSIENT and self.retryable:
            raise ValueError("only transient failures may be marked retryable")

    @property
    def should_reject(self) -> bool:
        return self.kind is SubmissionFailureKind.DEFINITIVE_REJECTION
