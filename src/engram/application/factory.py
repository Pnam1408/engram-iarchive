from __future__ import annotations

from engram.commitment.version import VersionCommitmentService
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

from .config import ApplicationConfig
from .context import ApplicationContext
from .services.version_commit import (
    PhysicalReadinessChecker,
    VersionCommitCoordinator,
)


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
            commitment_service = VersionCommitmentService()

            # Repositories share the single MetadataDB owned by this context.
            object_repository = ObjectRepository(db)
            version_repository = VersionRepository(db)
            delta_repository = VersionDeltaRepository(db)
            chunk_repository = ChunkRepository(db)
            index_repository = ObjectChunkIndexRepository(db)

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

            version_commit = VersionCommitCoordinator(
                db,
                physical_readiness,
                commitment_service=commitment_service,
                object_repository=object_repository,
                version_repository=version_repository,
                delta_repository=delta_repository,
                index_updater=index_updater,
                mmr_metadata_service=mmr_metadata_service,
            )
            return ApplicationContext(
                db=db,
                version_commit=version_commit,
            )
        except Exception:
            db.close()
            raise
