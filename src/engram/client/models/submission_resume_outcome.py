"""Outcome of one attempt to resume a prepared submission."""

from enum import Enum


class SubmissionResumeOutcome(str, Enum):
    COMPLETED = "completed"
    PENDING = "pending"
    REJECTED = "rejected"
    FAILED = "failed"
