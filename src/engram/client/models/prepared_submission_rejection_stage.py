"""Stages at which an immutable prepared submission can be rejected."""

from enum import Enum


class PreparedSubmissionRejectionStage(str, Enum):
    ADMISSION = "admission"
    INGESTION = "ingestion"
