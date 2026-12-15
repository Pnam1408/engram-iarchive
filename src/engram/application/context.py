from __future__ import annotations

from dataclasses import dataclass, field

from engram.application.coordination import ObjectLockManager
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
from .verification import VersionSignatureVerifier
from .verification import StorageSubmissionVerifier
from .registry import PendingChunkRegistry


@dataclass(slots=True)
class ApplicationContext:
    """Owns the runtime dependencies created for one Application instance."""

    db: MetadataDB
    version_commit: VersionCommitCoordinator
    version_signature_verifier: VersionSignatureVerifier
    storage_submission_verifier: StorageSubmissionVerifier
    version_admission: VersionAdmissionCoordinator
    submission_staging: SubmissionStagingService
    pending_chunk_registry: PendingChunkRegistry
    pending_chunk_source_resolver: PendingChunkSourceResolver
    pending_version_repository: PendingVersionRepository
    object_lock_manager: ObjectLockManager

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
