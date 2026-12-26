"""Immutable result of preparing a logical update for Application submission."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from engram.application.ports.models import (
        EncryptedChunkSubmission,
        VersionCandidate,
    )


@dataclass(frozen=True, slots=True)
class PreparedClientSubmission:
    """The signed Version candidate and its matching encrypted payload."""

    candidate: VersionCandidate
    encrypted_submission: EncryptedChunkSubmission

    def __post_init__(self) -> None:
        # Import lazily: importing Client models must not initialize the
        # Application composition root and its infrastructure dependencies.
        from engram.application.ports.models import (
            EncryptedChunkSubmission,
            VersionCandidate,
        )

        if not isinstance(self.candidate, VersionCandidate):
            raise TypeError("candidate must be a VersionCandidate")
        if not isinstance(self.encrypted_submission, EncryptedChunkSubmission):
            raise TypeError(
                "encrypted_submission must be an EncryptedChunkSubmission"
            )

        if self.candidate.delta != self.encrypted_submission.delta:
            raise ValueError("candidate and encrypted submission Delta must match")
        if (
            self.candidate.storage_submission
            != self.encrypted_submission.storage_submission
        ):
            raise ValueError(
                "candidate and encrypted submission StorageSubmission must match"
            )

    @property
    def version_id(self) -> str:
        return self.candidate.version.version_id

    @property
    def encrypted_chunks(self):
        return self.encrypted_submission.chunks
