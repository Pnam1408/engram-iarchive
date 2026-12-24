from __future__ import annotations

from engram.application.generation.coordinator import (
    CoordinatorState,
    GenerationCoordinator,
)
from engram.application.generation.lifecycle import (
    GenerationLifecycleCoordinator,
)
from engram.application.generation.workflow import (
    GenerationWorkflowCoordinator,
    GenerationWorkflowResult,
)
from engram.application.models import PendingVersion
from engram.application.services.encrypted_chunk_ingestion import (
    EncryptedChunkIngestionResult,
    EncryptedChunkIngestionService,
    InvalidEncryptedChunkSubmissionError,
)
from engram.application.services.pending_version_admission import (
    VersionAdmissionCoordinator,
)
from engram.application.version.lifecycle import (
    PendingVersionCommitCoordinator,
    PendingVersionStorageCoordinator,
    PendingVersionFailureCoordinator,
    PendingVersionFailureResult,
)

from engram.application.ports import (
    EncryptedChunkSubmission,
    VersionCandidate,
)
from engram.metadata.physical.models import GenerationStatus

from .models import (
    ApplicationIngestionResult,
    GenerationProcessingResult,
    ObjectReconciliationResult,
)


class ApplicationOrchestratorError(RuntimeError):
    """Base error for Application-level orchestration."""


class ApplicationOrchestrator:
    """Coordinate Version admission, ciphertext ingestion and storage lifecycle.

    Individual Coordinators remain responsible for their own domain workflows.
    This class only sequences those workflows and connects their results.
    """

    def __init__(
        self,
        *,
        version_admission: VersionAdmissionCoordinator,
        encrypted_chunk_ingestion: EncryptedChunkIngestionService,
        generation_coordinator: GenerationCoordinator,
        generation_lifecycle: GenerationLifecycleCoordinator,
        generation_workflow: GenerationWorkflowCoordinator,
        pending_version_storage: PendingVersionStorageCoordinator,
        pending_version_commit: PendingVersionCommitCoordinator,
        pending_version_failure: PendingVersionFailureCoordinator | None = None,
    ) -> None:
        dependencies = (
            ("version_admission", version_admission),
            ("encrypted_chunk_ingestion", encrypted_chunk_ingestion),
            ("generation_coordinator", generation_coordinator),
            ("generation_lifecycle", generation_lifecycle),
            ("generation_workflow", generation_workflow),
            ("pending_version_storage", pending_version_storage),
            ("pending_version_commit", pending_version_commit),
        )

        for name, dependency in dependencies:
            if dependency is None:
                raise TypeError(f"{name} is required")

        self._admission = version_admission
        self._ingestion = encrypted_chunk_ingestion
        self._generation_coordinator = generation_coordinator
        self._generation_lifecycle = generation_lifecycle
        self._generation_workflow = generation_workflow
        self._pending_storage = pending_version_storage
        self._pending_commit = pending_version_commit
        self._pending_failure = pending_version_failure

    def admit_version(
        self,
        candidate: VersionCandidate,
    ) -> PendingVersion:
        """Admit a signed Version candidate into the Pending chain."""

        if not isinstance(candidate, VersionCandidate):
            raise TypeError("candidate must be a VersionCandidate")

        return self._admission.admit(
            candidate.version,
            candidate.delta,
            candidate.storage_submission,
        )

    def submit_encrypted_chunks(
        self,
        submission: EncryptedChunkSubmission,
    ) -> ApplicationIngestionResult:
        """Verify and ingest ciphertext for an admitted Version.

        New encrypted chunks are appended to the shared OPEN Generation.
        The Generation Seal Policy is evaluated after a successful append. If
        it requests sealing, this method runs the sealed-Generation workflow
        and reconciles the affected Objects.

        If ingestion does not forward new chunks to the Generation (including
        reuse-only submissions), the target Object is reconciled immediately.
        """

        if not isinstance(submission, EncryptedChunkSubmission):
            raise TypeError("submission must be an EncryptedChunkSubmission")

        # Recover the two-step INVALID -> FAILED transition if the previous
        # process stopped after ingestion persisted INVALID but before the
        # failure coordinator rewound the Pending chain.
        if self._pending_failure is not None:
            self._pending_failure.reconcile_invalid_ciphertext(
                submission.delta.object_id,
                submission.delta.sequence,
            )

        try:
            ingestion = self._ingestion.ingest(
                delta=submission.delta,
                chunks=submission.chunks,
                submission=submission.storage_submission,
            )
        except InvalidEncryptedChunkSubmissionError:
            # The ingestion service persists CiphertextStatus.INVALID before
            # raising this conclusive verification failure. Terminalize the
            # candidate and cancel descendants before propagating the error.
            if self._pending_failure is not None:
                self._pending_failure.fail_invalid_ciphertext(
                    submission.delta.object_id,
                    submission.delta.sequence,
                )
            raise

        lifecycle = None
        generation_processing = None
        reconciliation = None

        if ingestion.forwarded_to_generation:
            lifecycle = self._generation_lifecycle.evaluate_active_generation()
            if lifecycle.sealed and lifecycle.generation_id is not None:
                generation_processing = self.process_generation(
                    lifecycle.generation_id
                )
        else:
            # This includes empty/reuse-only submissions and retries for which
            # the target PendingVersion was already physically READY.
            reconciliation = self.reconcile_object(submission.delta.object_id)

        return ApplicationIngestionResult(
            ingestion=ingestion,
            lifecycle=lifecycle,
            generation_processing=generation_processing,
            reconciliation=reconciliation,
        )

    def process_generation(
        self,
        generation_id: str,
    ) -> GenerationProcessingResult:
        """Run or resume one already-sealed Generation and reconcile Versions.

        Callers must seal an OPEN Generation through GenerationLifecycleCoordinator
        before entering this method. This method remains available for resuming
        persisted Generation workflow stages after a failure or restart.

        Logical Chunk metadata is published by GenerationWorkflowCoordinator
        only when the Generation reaches AVAILABLE. Therefore PendingVersion
        storage reconciliation and ordered commit are only triggered after
        an AVAILABLE result.
        """

        if not isinstance(generation_id, str) or not generation_id.strip():
            raise ValueError("generation_id must be a non-empty string")
        if self._generation_coordinator.active_generation_id == generation_id:
            raise ApplicationOrchestratorError(
                "Cannot process an OPEN Generation directly; evaluate the seal "
                "policy or flush it through GenerationLifecycleCoordinator first"
            )

        workflow = self._generation_workflow.run(generation_id)

        if workflow.generation_status is not GenerationStatus.AVAILABLE:
            return GenerationProcessingResult(
                workflow=workflow,
                storage=None,
                commits=(),
            )

        storage = self._pending_storage.on_generation_processed(generation_id)

        commits = tuple(
            self._pending_commit.commit_ready_prefix(object_id)
            for object_id in storage.affected_object_ids
        )

        return GenerationProcessingResult(
            workflow=workflow,
            storage=storage,
            commits=commits,
        )

    def evaluate_generation_lifecycle(
        self,
    ) -> GenerationProcessingResult | None:
        """Evaluate the active Generation policy and process it if sealed.

        This method is also the runtime entry point for duration-based sealing.
        A scheduler may call it periodically even when no new chunks arrive.
        """
        lifecycle = self._generation_lifecycle.evaluate_active_generation()
        if not lifecycle.sealed or lifecycle.generation_id is None:
            return None
        return self.process_generation(lifecycle.generation_id)

    def flush_generation(self) -> GenerationProcessingResult | None:
        """Manually seal and process the active non-empty Generation.

        Thresholds are intentionally bypassed. An existing seal-pending
        Generation is resumed rather than sealed a second time.
        """
        lifecycle = self._generation_lifecycle.seal_active_generation()
        if not lifecycle.sealed or lifecycle.generation_id is None:
            return None
        return self.process_generation(lifecycle.generation_id)

    def process_active_generation(
        self,
    ) -> GenerationProcessingResult | None:
        """Resume a seal-pending Generation; never implicitly flush an OPEN one."""
        if self._generation_coordinator.state is not CoordinatorState.SEAL_PENDING:
            return None

        generation_id = self._generation_coordinator.seal_pending_generation_id
        if generation_id is None:
            raise ApplicationOrchestratorError(
                "GenerationCoordinator is SEAL_PENDING without a Generation ID"
            )
        return self.process_generation(generation_id)

    def mark_unrecoverable_storage(
        self, object_id: str, sequence: int
    ) -> PendingVersionFailureResult:
        """Terminalize a Pending Version whose verified data is unrecoverable."""
        if self._pending_failure is None:
            raise ApplicationOrchestratorError(
                "Pending Version failure lifecycle is not configured"
            )
        return self._pending_failure.mark_unrecoverable_storage(object_id, sequence)

    def reconcile_object(
        self,
        object_id: str,
    ) -> ObjectReconciliationResult:
        """Re-evaluate physical readiness and commit the READY prefix."""

        if not isinstance(object_id, str) or not object_id.strip():
            raise ValueError("object_id must be a non-empty string")

        storage = self._pending_storage.reconcile_object(object_id)
        commit = self._pending_commit.commit_ready_prefix(object_id)

        return ObjectReconciliationResult(
            storage=storage,
            commit=commit,
        )
