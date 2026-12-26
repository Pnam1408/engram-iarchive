"""Stable failure categories used by submission resume orchestration."""

from enum import Enum


class SubmissionFailureKind(str, Enum):
    DEFINITIVE_REJECTION = "definitive_rejection"
    TRANSIENT = "transient"
    INTEGRITY = "integrity"
    CONFLICT = "conflict"
    UNKNOWN = "unknown"
