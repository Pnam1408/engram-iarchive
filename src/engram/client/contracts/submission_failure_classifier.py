"""Contract for classifying failures during submission resumption."""

from typing import Protocol

from engram.client.models import (
    SubmissionFailureClassification,
    SubmissionOperationStage,
)


class SubmissionFailureClassifier(Protocol):
    def classify(
        self,
        error: Exception,
        *,
        stage: SubmissionOperationStage,
    ) -> SubmissionFailureClassification:
        """Classify an exception without mutating submission lifecycle state."""
        ...
