from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class PendingVersionCommitResult:
    """Outcome of committing the contiguous READY prefix for one Object."""

    object_id: str
    committed_version_ids: tuple[str, ...]
    blocked_sequence: int | None = None
    blocked_reason: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.object_id, str) or not self.object_id.strip():
            raise ValueError("object_id must be a non-empty string")
        if not isinstance(self.committed_version_ids, tuple):
            raise TypeError("committed_version_ids must be a tuple")
        if any(not isinstance(item, str) or not item.strip() for item in self.committed_version_ids):
            raise ValueError("committed_version_ids must contain non-empty strings")
        if self.blocked_sequence is not None and (
            isinstance(self.blocked_sequence, bool)
            or not isinstance(self.blocked_sequence, int)
            or self.blocked_sequence < 1
        ):
            raise ValueError("blocked_sequence must be an integer >= 1 or None")
        if self.blocked_reason is not None and (
            not isinstance(self.blocked_reason, str) or not self.blocked_reason.strip()
        ):
            raise ValueError("blocked_reason must be a non-empty string or None")
        if (self.blocked_sequence is None) != (self.blocked_reason is None):
            raise ValueError("blocked_sequence and blocked_reason must be set together")
