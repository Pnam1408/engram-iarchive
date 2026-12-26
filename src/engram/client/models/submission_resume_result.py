"""Result of resuming one immutable prepared submission."""

from dataclasses import dataclass

from .prepared_submission_status import PreparedSubmissionStatus
from .submission_resume_outcome import SubmissionResumeOutcome


def _required_text(value: str, name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")


@dataclass(frozen=True, slots=True)
class SubmissionResumeResult:
    object_id: str
    version_id: str
    initial_status: PreparedSubmissionStatus
    final_status: PreparedSubmissionStatus
    outcome: SubmissionResumeOutcome
    error_code: str | None = None
    error_message: str | None = None

    def __post_init__(self) -> None:
        _required_text(self.object_id, "object_id")
        _required_text(self.version_id, "version_id")
        if not isinstance(self.initial_status, PreparedSubmissionStatus):
            raise TypeError("initial_status must be a PreparedSubmissionStatus")
        if not isinstance(self.final_status, PreparedSubmissionStatus):
            raise TypeError("final_status must be a PreparedSubmissionStatus")
        if not isinstance(self.outcome, SubmissionResumeOutcome):
            raise TypeError("outcome must be a SubmissionResumeOutcome")
        if self.error_code is not None:
            _required_text(self.error_code, "error_code")
        if self.error_message is not None and not isinstance(self.error_message, str):
            raise TypeError("error_message must be a string or None")

        if self.outcome is SubmissionResumeOutcome.COMPLETED:
            if self.final_status is not PreparedSubmissionStatus.RECONCILED:
                raise ValueError("COMPLETED requires final_status RECONCILED")
            if self.error_code is not None or self.error_message is not None:
                raise ValueError("COMPLETED cannot contain error information")
        elif self.outcome is SubmissionResumeOutcome.REJECTED:
            if self.final_status is not PreparedSubmissionStatus.REJECTED:
                raise ValueError("REJECTED requires final_status REJECTED")
            if self.error_code is None:
                raise ValueError("REJECTED requires error_code")
        elif self.outcome is SubmissionResumeOutcome.PENDING:
            if self.final_status in {
                PreparedSubmissionStatus.RECONCILED,
                PreparedSubmissionStatus.REJECTED,
            }:
                raise ValueError("PENDING requires a resumable final status")
        elif self.outcome is SubmissionResumeOutcome.FAILED:
            if self.error_code is None:
                raise ValueError("FAILED requires error_code")
