"""Lifecycle checkpoints for a durably stored Client prepared submission."""

from enum import Enum


class PreparedSubmissionStatus(str, Enum):
    """Last externally confirmed checkpoint of a prepared submission."""

    PREPARED = "prepared"
    ADMITTED = "admitted"
    SUBMITTED = "submitted"
    RECONCILED = "reconciled"
    REJECTED = "rejected"
