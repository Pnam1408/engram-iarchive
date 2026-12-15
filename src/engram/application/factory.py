from __future__ import annotations

from engram.application.resolution.pending_chunk_source_resolver import (
    PendingChunkSourceResolver,
)
from engram.application.staging.submission_staging_service import (
    SubmissionStagingService,
)
from engram.commitment.version import VersionCommitmentService
from engram.infrastructure.staging.local_submission_staging_store import (
    LocalSubmissionStagingStore,
)
from engram.metadata.database import MetadataDB
from engram.metadata.logical.repositories import (
    ChunkRepository,
    ObjectChunkIndexRepository,
    ObjectRepository,
    VersionDeltaRepository,
    VersionRepository,
)
from engram.metadata.logical.services.object_chunk_index_updater import (
    ObjectChunkIndexUpdater,
)
from engram.metadata.mmr.services import MMRMetadataService
from engram.metadata.pending.repositories import (
    PendingVersionRepository,
    ObjectPendingHeadRepository,
    PendingChunkSourceRepository,
)

from .config import ApplicationConfig
from .context import ApplicationContext
from .services.version_commit import (
    PhysicalReadinessChecker,
    VersionCommitCoordinator,
)
from .services.pending_version_admission import VersionAdmissionCoordinator
from .verification import (
    StorageSubmissionVerifier,
    VersionSignatureVerifier,
)
from .coordination import ObjectLockManager
from .registry import PendingChunkRegistry


class ApplicationFactory:
    """Composition root for the ENGRAM Application layer."""

    @staticmethod
    def create(
        config: ApplicationConfig,
        *,
        physical_readiness: PhysicalReadinessChecker,
    ) -> ApplicationContext:
        if not isinstance(config, ApplicationConfig):
            raise TypeError("config must be an ApplicationConfig")
        if not callable(getattr(physical_readiness, "is_ready", None)):
            raise TypeError("physical_readiness must provide is_ready(result)")

        db = MetadataDB(config.metadata_path)
        try:
            staging_store = LocalSubmissionStagingStore(config.submission_staging_path)

            submission_staging = SubmissionStagingService(
                staging_store,
            )
            commitment_service = VersionCommitmentService()

            # Repositories share the single MetadataDB owned by this context.
            object_repository = ObjectRepository(db)
            version_repository = VersionRepository(db)
            delta_repository = VersionDeltaRepository(db)
            chunk_repository = ChunkRepository(db)
            index_repository = ObjectChunkIndexRepository(db)

            pending_version_repository = PendingVersionRepository(db)
            pending_head_repository = ObjectPendingHeadRepository(db)
            pending_chunk_source_repository = PendingChunkSourceRepository(db)

            pending_chunk_registry = PendingChunkRegistry(
                repository=pending_chunk_source_repository,
                batch_factory=db.batch,
            )

            pending_chunk_source_resolver = PendingChunkSourceResolver(
                registry=pending_chunk_registry,
                staging_service=submission_staging,
            )

            index_updater = ObjectChunkIndexUpdater(
                index_repository,
                chunk_repository,
            )
            mmr_metadata_service = MMRMetadataService(
                db,
                commitment_service=commitment_service,
                object_repository=object_repository,
                version_repository=version_repository,
            )

            object_lock_manager = ObjectLockManager()

            version_signature_verifier = VersionSignatureVerifier(
                commitment_service=commitment_service,
            )
            storage_submission_verifier = StorageSubmissionVerifier(
                commitment_service=commitment_service,
            )

            pending_version_admission = VersionAdmissionCoordinator(
                db,
                pending_version_repository=pending_version_repository,
                pending_head_repository=pending_head_repository,
                version_repository=version_repository,
                object_repository=object_repository,
                commitment_service=commitment_service,
                version_signature_verifier=version_signature_verifier,
                storage_submission_verifier=storage_submission_verifier,
                lock_manager=object_lock_manager,
            )

            version_commit = VersionCommitCoordinator(
                db,
                physical_readiness,
                commitment_service=commitment_service,
                object_repository=object_repository,
                version_repository=version_repository,
                delta_repository=delta_repository,
                index_updater=index_updater,
                mmr_metadata_service=mmr_metadata_service,
                lock_manager=object_lock_manager,
            )

            return ApplicationContext(
                db=db,
                version_commit=version_commit,
                version_signature_verifier=version_signature_verifier,
                storage_submission_verifier=storage_submission_verifier,
                version_admission=pending_version_admission,
                submission_staging=submission_staging,
                pending_chunk_registry=pending_chunk_registry,
                pending_chunk_source_resolver=pending_chunk_source_resolver,
                pending_version_repository=pending_version_repository,
                object_lock_manager=object_lock_manager,
            )
        except Exception:
            db.close()
            raise
