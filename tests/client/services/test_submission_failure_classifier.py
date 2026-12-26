import pytest

from engram.application.services.encrypted_chunk_ingestion import (
    ChunkAvailabilityError,
    ConflictingEncryptedChunkRetryError,
    GenerationIngestionError,
    InvalidEncryptedChunkSubmissionError,
    PendingSubmissionMismatchError,
)
from engram.application.services.pending_version_admission import (
    AdmissionPersistenceError,
    InvalidVersionSignatureError,
    PendingChainCorruptionError,
)
from engram.client.models import (
    PreparedSubmissionRejectionStage,
    SubmissionFailureKind,
    SubmissionOperationStage,
)
from engram.client.services.submission_failure_classifier import (
    DefaultSubmissionFailureClassifier,
)


@pytest.fixture
def classifier():
    return DefaultSubmissionFailureClassifier()


def test_invalid_version_signature_is_definitive_admission_rejection(classifier):
    result = classifier.classify(
        InvalidVersionSignatureError("invalid"),
        stage=SubmissionOperationStage.ADMISSION,
    )

    assert result.kind is SubmissionFailureKind.DEFINITIVE_REJECTION
    assert result.rejection_stage is PreparedSubmissionRejectionStage.ADMISSION
    assert result.retryable is False
    assert result.should_reject is True


def test_invalid_ciphertext_is_definitive_ingestion_rejection(classifier):
    result = classifier.classify(
        InvalidEncryptedChunkSubmissionError("invalid"),
        stage=SubmissionOperationStage.INGESTION,
    )

    assert result.kind is SubmissionFailureKind.DEFINITIVE_REJECTION
    assert result.rejection_stage is PreparedSubmissionRejectionStage.INGESTION


def test_application_persistence_failure_is_retryable(classifier):
    result = classifier.classify(
        AdmissionPersistenceError("persistence"),
        stage=SubmissionOperationStage.ADMISSION,
    )

    assert result.kind is SubmissionFailureKind.TRANSIENT
    assert result.retryable is True
    assert result.rejection_stage is None


def test_availability_and_generation_failures_are_retryable(classifier):
    for error in (
        ChunkAvailabilityError("unavailable"),
        GenerationIngestionError("generation"),
    ):
        result = classifier.classify(
            error,
            stage=SubmissionOperationStage.INGESTION,
        )
        assert result.kind is SubmissionFailureKind.TRANSIENT
        assert result.retryable is True
        assert result.rejection_stage is None


def test_payload_mismatch_and_conflicting_retry_are_integrity_failures(classifier):
    for error in (
        PendingSubmissionMismatchError("mismatch"),
        ConflictingEncryptedChunkRetryError("conflict"),
    ):
        result = classifier.classify(
            error,
            stage=SubmissionOperationStage.INGESTION,
        )
        assert result.kind is SubmissionFailureKind.INTEGRITY
        assert result.retryable is False
        assert result.rejection_stage is None


def test_pending_chain_corruption_is_not_a_rejection(classifier):
    result = classifier.classify(
        PendingChainCorruptionError("corrupt"),
        stage=SubmissionOperationStage.ADMISSION,
    )

    assert result.kind is SubmissionFailureKind.INTEGRITY
    assert result.should_reject is False


def test_timeout_is_retryable_but_unknown_error_is_not(classifier):
    timeout = classifier.classify(
        TimeoutError("timeout"),
        stage=SubmissionOperationStage.INGESTION,
    )
    unknown = classifier.classify(
        RuntimeError("unexpected"),
        stage=SubmissionOperationStage.INGESTION,
    )

    assert timeout.kind is SubmissionFailureKind.TRANSIENT
    assert timeout.retryable is True
    assert unknown.kind is SubmissionFailureKind.UNKNOWN
    assert unknown.retryable is False
    assert unknown.rejection_stage is None


def test_failure_classification_rejects_inconsistent_fields():
    from engram.client.models import SubmissionFailureClassification

    with pytest.raises(ValueError):
        SubmissionFailureClassification(
            kind=SubmissionFailureKind.DEFINITIVE_REJECTION,
            error_code="InvalidVersionSignatureError",
            retryable=False,
        )

    with pytest.raises(ValueError):
        SubmissionFailureClassification(
            kind=SubmissionFailureKind.INTEGRITY,
            error_code="IntegrityError",
            retryable=True,
        )
