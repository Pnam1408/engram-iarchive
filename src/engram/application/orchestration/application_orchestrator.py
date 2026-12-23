from __future__ import annotations

from engram.application.generation.coordinator import GenerationCoordinator
from engram.application.generation.workflow import (
    GenerationWorkflowCoordinator,
    GenerationWorkflowResult,
)
from engram.application.models import PendingVersion
from engram.application.services.encrypted_chunk_ingestion import (
    EncryptedChunkIngestionResult,
    EncryptedChunkIngestionService,
)
from engram.application.services.pending_version_admission import (
    VersionAdmissionCoordinator,
)
from engram.application.version.lifecycle import (
    PendingVersionCommitCoordinator,
    PendingVersionStorageCoordinator,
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
        generation_workflow: GenerationWorkflowCoordinator,
        pending_version_storage: PendingVersionStorageCoordinator,
        pending_version_commit: PendingVersionCommitCoordinator,
    ) -> None:
        dependencies = (
            ("version_admission", version_admission),
            ("encrypted_chunk_ingestion", encrypted_chunk_ingestion),
            ("generation_coordinator", generation_coordinator),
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
        self._generation_workflow = generation_workflow
        self._pending_storage = pending_version_storage
        self._pending_commit = pending_version_commit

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
        They are not sealed or processed automatically.

        If no new ciphertext is submitted, reconcile and attempt to commit
        the target Object immediately.
        """

        if not isinstance(submission, EncryptedChunkSubmission):
            raise TypeError("submission must be an EncryptedChunkSubmission")

        ingestion = self._ingestion.ingest(
            delta=submission.delta,
            chunks=submission.chunks,
            submission=submission.storage_submission,
        )

        reconciliation = None

        if not submission.chunks:
            reconciliation = self.reconcile_object(submission.delta.object_id)

        return ApplicationIngestionResult(
            ingestion=ingestion,
            reconciliation=reconciliation,
        )

    def process_generation(
        self,
        generation_id: str,
    ) -> GenerationProcessingResult:
        """Run or resume one Generation and reconcile affected Versions.

        Logical Chunk metadata is published by GenerationWorkflowCoordinator
        only when the Generation reaches AVAILABLE. Therefore PendingVersion
        storage reconciliation and ordered commit are only triggered after
        an AVAILABLE result.
        """

        if not isinstance(generation_id, str) or not generation_id.strip():
            raise ValueError("generation_id must be a non-empty string")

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

    def process_active_generation(
        self,
    ) -> GenerationProcessingResult | None:
        """Process the current OPEN or seal-pending Generation.

        Returns None when there is no Generation waiting to be processed.
        """

        generation_id = (
            self._generation_coordinator.active_generation_id
            or self._generation_coordinator.seal_pending_generation_id
        )

        if generation_id is None:
            return None

        return self.process_generation(generation_id)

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
