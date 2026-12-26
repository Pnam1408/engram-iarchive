"""Conservative, stage-aware classification of submission-resume failures."""

from __future__ import annotations

from engram.application.services.encrypted_chunk_ingestion import (
    ChunkAvailabilityError,
    ConflictingEncryptedChunkRetryError,
    EncryptedChunkIngestionError,
    GenerationIngestionError,
    InvalidEncryptedChunkSubmissionError,
    PendingSubmissionMismatchError,
    PendingVersionNotAdmissibleError,
)
from engram.application.services.pending_version_admission import (
    AdmissionHeadConflictError,
    AdmissionObjectNotFoundError,
    AdmissionPersistenceError,
    InvalidStorageSubmissionSignatureError,
    InvalidVersionCandidateError,
    InvalidVersionSignatureError,
    PendingChainCorruptionError,
    PendingVersionAlreadyExistsError,
)
from engram.client.contracts.prepared_submission_repository import (
    PreparedSubmissionRepositoryConflict,
    PreparedSubmissionRepositoryIntegrityError,
)
from engram.client.infrastructure.prepared_submission.local_prepared_submission_store import (
    PreparedSubmissionStoreConflict,
    PreparedSubmissionStoreIntegrityError,
)
from engram.client.models import (
    PreparedSubmissionRejectionStage,
    SubmissionFailureClassification,
    SubmissionFailureKind,
    SubmissionOperationStage,
)
from engram.client.services.client_state_reconciler import (
    ClientStateReconciliationConflict,
)
from engram.client.services.client_state_recovery_builder import (
    ClientStateRecoveryError,
)


class DefaultSubmissionFailureClassifier:
    """Classify known domain failures; unknown failures never cause rejection.

    The classifier is deliberately side-effect free. In particular, returning
    DEFINITIVE_REJECTION is only a recommendation to the coordinator; the
    coordinator must still persist REJECTED using the repository CAS contract.
    """

    def classify(
        self,
        error: Exception,
        *,
        stage: SubmissionOperationStage,
    ) -> SubmissionFailureClassification:
        if not isinstance(error, Exception):
            raise TypeError("error must be an Exception")
        if not isinstance(stage, SubmissionOperationStage):
            raise TypeError("stage must be a SubmissionOperationStage")

        if stage is SubmissionOperationStage.ADMISSION:
            return self._classify_admission(error)
        if stage is SubmissionOperationStage.INGESTION:
            return self._classify_ingestion(error)
        if stage is SubmissionOperationStage.RECONCILIATION:
            return self._classify_reconciliation(error)
        return self._classify_local(error)

    @staticmethod
    def _result(
        error: Exception,
        kind: SubmissionFailureKind,
        *,
        retryable: bool = False,
        rejection_stage: PreparedSubmissionRejectionStage | None = None,
    ) -> SubmissionFailureClassification:
        return SubmissionFailureClassification(
            kind=kind,
            error_code=type(error).__name__,
            retryable=retryable,
            rejection_stage=rejection_stage,
        )

    def _classify_admission(
        self, error: Exception
    ) -> SubmissionFailureClassification:
        if isinstance(
            error,
            (
                AdmissionObjectNotFoundError,
                AdmissionHeadConflictError,
                InvalidVersionCandidateError,
                InvalidVersionSignatureError,
                InvalidStorageSubmissionSignatureError,
            ),
        ):
            return self._result(
                error,
                SubmissionFailureKind.DEFINITIVE_REJECTION,
                rejection_stage=PreparedSubmissionRejectionStage.ADMISSION,
            )
        if isinstance(error, PendingVersionAlreadyExistsError):
            return self._result(error, SubmissionFailureKind.CONFLICT)
        if isinstance(error, PendingChainCorruptionError):
            return self._result(error, SubmissionFailureKind.INTEGRITY)
        if isinstance(error, AdmissionPersistenceError):
            return self._result(error, SubmissionFailureKind.TRANSIENT, retryable=True)
        return self._classify_transport_or_unknown(error)

    def _classify_ingestion(
        self, error: Exception
    ) -> SubmissionFailureClassification:
        if isinstance(error, InvalidEncryptedChunkSubmissionError):
            return self._result(
                error,
                SubmissionFailureKind.DEFINITIVE_REJECTION,
                rejection_stage=PreparedSubmissionRejectionStage.INGESTION,
            )
        if isinstance(
            error,
            (PendingSubmissionMismatchError, ConflictingEncryptedChunkRetryError),
        ):
            return self._result(error, SubmissionFailureKind.INTEGRITY)
        if isinstance(error, PendingVersionNotAdmissibleError):
            return self._result(error, SubmissionFailureKind.CONFLICT)
        if isinstance(error, (ChunkAvailabilityError, GenerationIngestionError)):
            return self._result(error, SubmissionFailureKind.TRANSIENT, retryable=True)
        if isinstance(error, EncryptedChunkIngestionError):
            return self._result(error, SubmissionFailureKind.UNKNOWN)
        return self._classify_transport_or_unknown(error)

    def _classify_reconciliation(
        self, error: Exception
    ) -> SubmissionFailureClassification:
        if isinstance(error, ClientStateReconciliationConflict):
            return self._result(error, SubmissionFailureKind.TRANSIENT, retryable=True)
        if isinstance(error, ClientStateRecoveryError):
            return self._result(error, SubmissionFailureKind.INTEGRITY)
        return self._classify_transport_or_unknown(error)

    def _classify_local(
        self, error: Exception
    ) -> SubmissionFailureClassification:
        if isinstance(
            error,
            (PreparedSubmissionRepositoryConflict, PreparedSubmissionStoreConflict),
        ):
            return self._result(error, SubmissionFailureKind.CONFLICT)
        if isinstance(
            error,
            (
                PreparedSubmissionRepositoryIntegrityError,
                PreparedSubmissionStoreIntegrityError,
            ),
        ):
            return self._result(error, SubmissionFailureKind.INTEGRITY)
        return self._classify_transport_or_unknown(error)

    def _classify_transport_or_unknown(
        self, error: Exception
    ) -> SubmissionFailureClassification:
        if isinstance(error, (TimeoutError, ConnectionError, OSError)):
            return self._result(error, SubmissionFailureKind.TRANSIENT, retryable=True)
        return self._result(error, SubmissionFailureKind.UNKNOWN)
