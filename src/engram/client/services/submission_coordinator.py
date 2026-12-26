"""Crash-safe orchestration for resuming immutable prepared submissions."""

from __future__ import annotations

from time import time_ns
from typing import Callable

from engram.application.ports.application_port import ApplicationPort
from engram.application.services.pending_version_admission import VersionAdmissionStatus
from engram.client.contracts.prepared_submission_repository import (
    PreparedSubmissionRepository,
    PreparedSubmissionRepositoryConflict,
    PreparedSubmissionRepositoryIntegrityError,
)
from engram.client.models import (
    PreparedSubmissionStatus,
    SubmissionFailureKind,
    SubmissionOperationStage,
    SubmissionResumeOutcome,
    SubmissionResumeReport,
    SubmissionResumeResult,
)
from engram.client.services.client_state_reconciler import ClientStateReconciler
from engram.client.services.prepared_submission_recovery_service import (
    PreparedSubmissionRecoveryService,
)
from engram.client.services.submission_failure_classifier import (
    DefaultSubmissionFailureClassifier,
)


class SubmissionCoordinatorError(Exception):
    """Base error for submission-resume coordination."""


class SubmissionResumeOrderingError(SubmissionCoordinatorError):
    """An earlier non-terminal Version prevents resuming this Version."""


class SubmissionCoordinator:
    """Resume prepared submissions from their last durable checkpoint.

    A private process-local per-Object lock serializes coordinator instances
    sharing this instance. It is deliberately distinct from the reconciler's
    lock: ClientStateReconciler acquires its own non-reentrant Object lock.
    """

    def __init__(
        self,
        *,
        application: ApplicationPort,
        repository: PreparedSubmissionRepository,
        recovery_service: PreparedSubmissionRecoveryService,
        state_reconciler: ClientStateReconciler,
        failure_classifier=None,
        clock_ms: Callable[[], int] | None = None,
    ) -> None:
        for name, value in (
            ("application", application),
            ("repository", repository),
            ("recovery_service", recovery_service),
            ("state_reconciler", state_reconciler),
        ):
            if value is None:
                raise TypeError(f"{name} is required")
        for method in ("admit_version", "submit_encrypted_chunks"):
            if not callable(getattr(application, method, None)):
                raise TypeError(f"application must provide {method}()")
        for method in ("get", "list_resumable", "transition"):
            if not callable(getattr(repository, method, None)):
                raise TypeError(f"repository must provide {method}()")
        if not callable(getattr(recovery_service, "recover", None)):
            raise TypeError("recovery_service must provide recover()")
        if not callable(getattr(state_reconciler, "reconcile", None)):
            raise TypeError("state_reconciler must provide reconcile()")
        if failure_classifier is None:
            failure_classifier = DefaultSubmissionFailureClassifier()
        if not callable(getattr(failure_classifier, "classify", None)):
            raise TypeError("failure_classifier must provide classify()")
        if clock_ms is None:
            clock_ms = lambda: time_ns() // 1_000_000
        if not callable(clock_ms):
            raise TypeError("clock_ms must be callable")

        from threading import Lock

        self._application = application
        self._repository = repository
        self._recovery = recovery_service
        self._reconciler = state_reconciler
        self._classifier = failure_classifier
        self._clock_ms = clock_ms
        self._guard = Lock()
        self._object_locks = {}

    def _lock_for(self, object_id: str):
        from threading import Lock
        with self._guard:
            lock = self._object_locks.get(object_id)
            if lock is None:
                lock = Lock()
                self._object_locks[object_id] = lock
            return lock

    def resume_all(self) -> SubmissionResumeReport:
        recovery = self._recovery.recover()
        verified = set(recovery.verified_version_ids)
        resumable_ids = set(recovery.resumable_version_ids)
        records = self._repository.list_resumable()
        records = [
            item for item in records
            if item.version_id in verified and item.version_id in resumable_ids
        ]
        records.sort(key=lambda item: (
            item.object_id, item.prepared.candidate.version.sequence,
            item.created_at, item.version_id
        ))
        results = []
        blocked_objects = set()
        for item in records:
            if item.object_id in blocked_objects:
                results.append(self._make_result(
                    item.object_id, item.version_id, item.status, item.status,
                    SubmissionResumeOutcome.PENDING,
                    "EarlierVersionNotCompleted",
                    "An earlier pending Version for this Object has not completed.",
                ))
                continue
            result = self.resume_version(
                item.object_id, item.version_id, _recovery_verified=True
            )
            results.append(result)
            if result.outcome is not SubmissionResumeOutcome.COMPLETED:
                blocked_objects.add(item.object_id)
        return SubmissionResumeReport(tuple(results))

    def resume_object(self, object_id: str) -> SubmissionResumeReport:
        if not isinstance(object_id, str) or not object_id:
            raise ValueError("object_id must be a non-empty string")
        recovery = self._recovery.recover()
        verified = set(recovery.verified_version_ids)
        resumable_ids = set(recovery.resumable_version_ids)
        records = [
            item for item in self._repository.list_resumable(object_id)
            if item.version_id in verified and item.version_id in resumable_ids
        ]
        records.sort(key=lambda item: (
            item.prepared.candidate.version.sequence,
            item.created_at,
            item.version_id,
        ))
        results = []
        blocked = False
        for item in records:
            if blocked:
                results.append(self._make_result(
                    item.object_id, item.version_id, item.status, item.status,
                    SubmissionResumeOutcome.PENDING,
                    "EarlierVersionNotCompleted",
                    "An earlier pending Version for this Object has not completed.",
                ))
                continue
            result = self.resume_version(
                object_id, item.version_id, _recovery_verified=True
            )
            results.append(result)
            if result.outcome is not SubmissionResumeOutcome.COMPLETED:
                blocked = True
        return SubmissionResumeReport(tuple(results))

    def resume_version(
        self, object_id: str, version_id: str, *, _recovery_verified: bool = False
    ) -> SubmissionResumeResult:
        if not isinstance(object_id, str) or not object_id:
            raise ValueError("object_id must be a non-empty string")
        if not isinstance(version_id, str) or not version_id:
            raise ValueError("version_id must be a non-empty string")

        with self._lock_for(object_id):
            if not _recovery_verified:
                recovery = self._recovery.recover()
                if version_id not in set(recovery.verified_version_ids):
                    return self._make_result(
                        object_id, version_id, PreparedSubmissionStatus.PREPARED,
                        PreparedSubmissionStatus.PREPARED, SubmissionResumeOutcome.FAILED,
                        "PreparedSubmissionNotVerified",
                        "Recovery did not verify this submission's metadata and payload.",
                    )
                if version_id not in set(recovery.resumable_version_ids):
                    terminal = self._repository.get(object_id, version_id)
                    status = (
                        terminal.status
                        if terminal is not None
                        else PreparedSubmissionStatus.PREPARED
                    )
                    if status is PreparedSubmissionStatus.RECONCILED:
                        return self._make_result(
                            object_id, version_id, status, status,
                            SubmissionResumeOutcome.COMPLETED,
                        )
                    if status is PreparedSubmissionStatus.REJECTED:
                        return self._make_result(
                            object_id, version_id, status, status,
                            SubmissionResumeOutcome.REJECTED,
                            "PreviouslyRejected",
                            "The submission is terminally rejected.",
                        )
                    return self._make_result(
                        object_id, version_id, status, status,
                        SubmissionResumeOutcome.FAILED,
                        "PreparedSubmissionNotResumable",
                        "The submission is not in a resumable lifecycle state.",
                    )

            try:
                record = self._repository.get(object_id, version_id)
                if record is None:
                    raise PreparedSubmissionRepositoryIntegrityError(
                        "Prepared submission metadata does not exist"
                    )
                if record.object_id != object_id or record.version_id != version_id:
                    raise PreparedSubmissionRepositoryIntegrityError(
                        "Prepared submission identity mismatch"
                    )
            except Exception as exc:
                return self._make_result(
                    object_id, version_id, PreparedSubmissionStatus.PREPARED,
                    PreparedSubmissionStatus.PREPARED, SubmissionResumeOutcome.FAILED,
                    type(exc).__name__, str(exc),
                )

            # A Version may only be resumed after every earlier resumable
            # Version for the same Object has reached a terminal checkpoint.
            # This protects parent/child ordering when callers use resume_version
            # directly instead of resume_object/resume_all.
            try:
                earlier = [
                    item for item in self._repository.list_resumable(object_id)
                    if item.version_id != version_id
                    and item.prepared.candidate.version.sequence
                    < record.prepared.candidate.version.sequence
                ]
            except Exception as exc:
                return self._make_result(
                    object_id, version_id, record.status, record.status,
                    SubmissionResumeOutcome.FAILED, type(exc).__name__, str(exc),
                )
            if earlier:
                return self._make_result(
                    object_id, version_id, record.status, record.status,
                    SubmissionResumeOutcome.PENDING,
                    "EarlierVersionNotCompleted",
                    "An earlier resumable Version for this Object must be processed first.",
                )

            initial_status = record.status
            while True:
                if record.status is PreparedSubmissionStatus.RECONCILED:
                    return self._make_result(
                        object_id, version_id, initial_status, record.status,
                        SubmissionResumeOutcome.COMPLETED,
                    )
                if record.status is PreparedSubmissionStatus.REJECTED:
                    return self._make_result(
                        object_id, version_id, initial_status, record.status,
                        SubmissionResumeOutcome.REJECTED,
                        "PreviouslyRejected",
                        "The submission is terminally rejected.",
                    )
                if record.status is PreparedSubmissionStatus.PREPARED:
                    record, result = self._admit(record, initial_status)
                elif record.status is PreparedSubmissionStatus.ADMITTED:
                    record, result = self._ingest(record, initial_status)
                elif record.status is PreparedSubmissionStatus.SUBMITTED:
                    record, result = self._reconcile(record, initial_status)
                else:
                    return self._make_result(
                        object_id, version_id, initial_status, record.status,
                        SubmissionResumeOutcome.FAILED, "UnknownSubmissionStatus",
                        "Unsupported prepared submission status.",
                    )
                if result is not None:
                    return result

    def _admit(self, record, initial_status):
        stage = SubmissionOperationStage.ADMISSION
        try:
            candidate = record.prepared.candidate
            receipt = self._application.admit_version(candidate)
            version = candidate.version
            if (
                receipt.object_id != record.object_id
                or receipt.version_id != record.version_id
                or receipt.sequence != version.sequence
                or not isinstance(receipt.admitted_at, int)
                or receipt.admitted_at < version.created_at
                or receipt.status not in {
                    VersionAdmissionStatus.ADMITTED,
                    VersionAdmissionStatus.ALREADY_ADMITTED,
                }
            ):
                raise ValueError("Application returned an invalid admission receipt")
            updated = self._repository.transition(
                record.object_id, record.version_id,
                expected_status=record.status,
                expected_revision=record.revision,
                new_status=PreparedSubmissionStatus.ADMITTED,
                updated_at=max(self._clock_ms(), record.updated_at),
            )
            return updated, None
        except Exception as exc:
            return self._handle_failure(record, initial_status, stage, exc)

    def _ingest(self, record, initial_status):
        stage = SubmissionOperationStage.INGESTION
        try:
            submission = record.prepared.encrypted_submission
            receipt = self._application.submit_encrypted_chunks(submission)
            expected_ids = frozenset(chunk.chunk_id for chunk in submission.chunks)
            if (
                receipt.version_id != record.version_id
                or receipt.submitted_chunk_ids != expected_ids
                or isinstance(receipt.accepted_chunk_count, bool)
                or not isinstance(receipt.accepted_chunk_count, int)
                or receipt.accepted_chunk_count > len(expected_ids)
                or receipt.ciphertext_verified is not True
                or receipt.availability_satisfied is not True
            ):
                raise ValueError("Application returned an invalid ingestion receipt")
            updated = self._repository.transition(
                record.object_id, record.version_id,
                expected_status=record.status,
                expected_revision=record.revision,
                new_status=PreparedSubmissionStatus.SUBMITTED,
                updated_at=max(self._clock_ms(), record.updated_at),
                receipt=receipt,
            )
            return updated, None
        except Exception as exc:
            return self._handle_failure(record, initial_status, stage, exc)

    def _reconcile(self, record, initial_status):
        stage = SubmissionOperationStage.RECONCILIATION
        try:
            plan = self._reconciler.reconcile(record.object_id)
            state = plan.object_state
            pending_ids = {
                item.version.version_id for item in state.pending_versions
            }
            committed_id = (
                state.committed_head_version.version_id
                if state.committed_head_version is not None else None
            )
            if record.version_id not in pending_ids and record.version_id != committed_id:
                return None, self._make_result(
                    record.object_id, record.version_id, initial_status,
                    record.status, SubmissionResumeOutcome.PENDING,
                    "VersionNotYetReconciled",
                    "Application snapshot does not yet include this Version.",
                )
            updated = self._repository.transition(
                record.object_id, record.version_id,
                expected_status=record.status,
                expected_revision=record.revision,
                new_status=PreparedSubmissionStatus.RECONCILED,
                updated_at=max(self._clock_ms(), record.updated_at),
            )
            return updated, None
        except Exception as exc:
            return self._handle_failure(record, initial_status, stage, exc)

    def _handle_failure(self, record, initial_status, stage, error):
        try:
            classification = self._classifier.classify(error, stage=stage)
        except Exception as classifier_error:
            classification = None
            error = classifier_error

        if classification is not None and classification.kind is SubmissionFailureKind.DEFINITIVE_REJECTION:
            try:
                updated = self._repository.transition(
                    record.object_id, record.version_id,
                    expected_status=record.status,
                    expected_revision=record.revision,
                    new_status=PreparedSubmissionStatus.REJECTED,
                    updated_at=max(self._clock_ms(), record.updated_at),
                    rejection_stage=classification.rejection_stage,
                )
                return updated, self._make_result(
                    record.object_id, record.version_id, initial_status,
                    updated.status, SubmissionResumeOutcome.REJECTED,
                    classification.error_code, str(error),
                )
            except Exception as persist_error:
                error = persist_error
        kind = classification.kind if classification is not None else SubmissionFailureKind.UNKNOWN
        outcome = (
            SubmissionResumeOutcome.PENDING
            if kind is SubmissionFailureKind.TRANSIENT
            else SubmissionResumeOutcome.FAILED
        )
        return record, self._make_result(
            record.object_id, record.version_id, initial_status, record.status,
            outcome,
            classification.error_code if classification is not None else type(error).__name__,
            str(error),
        )

    @staticmethod
    def _make_result(
        object_id, version_id, initial_status, final_status, outcome,
        error_code=None, error_message=None,
    ):
        return SubmissionResumeResult(
            object_id=object_id,
            version_id=version_id,
            initial_status=initial_status,
            final_status=final_status,
            outcome=outcome,
            error_code=error_code,
            error_message=error_message,
        )
