from __future__ import annotations

from dataclasses import dataclass, field

from engram.application.coordination import ObjectLockManager
from engram.application.generation.availability.service import (
    GenerationAvailabilityService,
)
from engram.application.generation.coordinator import GenerationCoordinator
from engram.application.generation.lifecycle import GenerationLifecycleCoordinator
from engram.application.generation.distribution.service import ShardDistributionService
from engram.application.generation.manager import GenerationManager
from engram.application.generation.workflow.coordinator import (
    GenerationWorkflowCoordinator,
)
from engram.application.resolution.pending_chunk_source_resolver import (
    PendingChunkSourceResolver,
)
from engram.application.services.pending_version_admission import (
    VersionAdmissionCoordinator,
)
from engram.application.staging.submission_staging_service import (
    SubmissionStagingService,
)
from engram.metadata.database import MetadataDB
from engram.metadata.pending.repositories import PendingVersionRepository
from .services.version_commit import VersionCommitCoordinator
from .services.encrypted_chunk_ingestion import EncryptedChunkIngestionService
from .version.lifecycle import (
    PendingVersionStorageCoordinator,
    PendingVersionCommitCoordinator,
    PendingVersionFailureCoordinator,
)
from .verification import VersionSignatureVerifier
from .verification import StorageSubmissionVerifier
from .registry import PendingChunkRegistry
from .orchestration import ApplicationOrchestrator


@dataclass(slots=True)
class ApplicationContext:
    """Owns the runtime dependencies created for one Application instance."""

    db: MetadataDB

    version_signature_verifier: VersionSignatureVerifier
    storage_submission_verifier: StorageSubmissionVerifier
    version_admission: VersionAdmissionCoordinator

    submission_staging: SubmissionStagingService
    pending_chunk_registry: PendingChunkRegistry
    pending_chunk_source_resolver: PendingChunkSourceResolver
    pending_version_repository: PendingVersionRepository
    encrypted_chunk_ingestion: EncryptedChunkIngestionService

    object_lock_manager: ObjectLockManager
    version_commit: VersionCommitCoordinator
    pending_version_storage: PendingVersionStorageCoordinator
    pending_version_commit: PendingVersionCommitCoordinator
    pending_version_failure: PendingVersionFailureCoordinator

    generation_coordinator: GenerationCoordinator
    generation_lifecycle: GenerationLifecycleCoordinator
    generation_manager: GenerationManager
    shard_distribution: ShardDistributionService
    generation_availability: GenerationAvailabilityService
    generation_workflow: GenerationWorkflowCoordinator

    orchestrator: ApplicationOrchestrator

    _closed: bool = field(default=False, init=False, repr=False)

    @property
    def is_closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        if self._closed:
            return
        self.db.close()
        self._closed = True

    def __enter__(self) -> ApplicationContext:
        if self._closed:
            raise RuntimeError("ApplicationContext is closed")
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> bool:
        self.close()
        return False
