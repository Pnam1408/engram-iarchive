"""Stages at which a submission-resume operation can fail."""

from enum import Enum


class SubmissionOperationStage(str, Enum):
    ADMISSION = "admission"
    INGESTION = "ingestion"
    RECONCILIATION = "reconciliation"
    LOCAL = "local"
