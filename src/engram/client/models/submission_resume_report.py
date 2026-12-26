"""Aggregate report for a batch of submission-resume attempts."""

from dataclasses import dataclass

from .submission_resume_outcome import SubmissionResumeOutcome
from .submission_resume_result import SubmissionResumeResult


@dataclass(frozen=True, slots=True)
class SubmissionResumeReport:
    results: tuple[SubmissionResumeResult, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.results, tuple):
            raise TypeError("results must be a tuple")
        if any(not isinstance(item, SubmissionResumeResult) for item in self.results):
            raise TypeError("results must contain SubmissionResumeResult instances")
        identities = [(item.object_id, item.version_id) for item in self.results]
        if len(identities) != len(set(identities)):
            raise ValueError("results must not contain duplicate Object/Version pairs")

    @property
    def completed_count(self) -> int:
        return self._count(SubmissionResumeOutcome.COMPLETED)

    @property
    def pending_count(self) -> int:
        return self._count(SubmissionResumeOutcome.PENDING)

    @property
    def rejected_count(self) -> int:
        return self._count(SubmissionResumeOutcome.REJECTED)

    @property
    def failed_count(self) -> int:
        return self._count(SubmissionResumeOutcome.FAILED)

    @property
    def total_count(self) -> int:
        return len(self.results)

    def _count(self, outcome: SubmissionResumeOutcome) -> int:
        return sum(item.outcome is outcome for item in self.results)
