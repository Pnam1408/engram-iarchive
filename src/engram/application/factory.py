from __future__ import annotations

from engram.commitment.version import VersionCommitmentService
from engram.commitment.snapshot import SnapshotCommitmentService
from engram.commitment.generation import GenerationCommitmentService
from engram.commitment.shard_merkle import ShardCommitmentService
from engram.commitment.encrypted_chunks import EncryptedChunkCommitmentService
from engram.zk.shard_post import (
    CircuitArtifactManager,
    ShardPoStVerifier,
    CircuitArtifactRole,
)
from engram.infrastructure.staging import (
    LocalSubmissionStagingStore,
)
from engram.infrastructure.generation_buffer import GenerationBufferFactory
from engram.processing.erasure_coding import ReedSolomonEncoder
from engram.processing.storage import (
    StorageProcessor,
    StorageNodeClient,
    FilesystemStorageBackend,
)
from engram.metadata.database import MetadataDB
from engram.metadata.logical.repositories import (
    ChunkRepository,
    ObjectChunkIndexRepository,
    ObjectRepository,
    VersionDeltaRepository,
    VersionRepository,
    CheckpointRepository,
    CheckpointEntryRepository,
    ChunkDedupIndexRepository,
)
from engram.metadata.pending.repositories import (
    PendingVersionRepository,
    ObjectPendingHeadRepository,
    PendingChunkSourceRepository,
    SubmissionIngestionReceiptRepository,
    PendingChunkPlacementRepository,
)
from engram.metadata.physical.repositories import (
    GenerationManifestEntryRepository,
    GenerationRepository,
    ShardPlacementRepository,
    StorageReceiptRepository,
    GenerationManifestRepository,
    ChunkPlacementRepository,
    GenerationShardRepository,
    GenerationShardCommitmentEntryRepository,
    GenerationShardCommitmentRepository,
)
from engram.metadata.logical.services import (
    DeltaApplier,
    ObjectChunkIndexUpdater,
    ObjectChunkIndexRebuilder,
    CheckpointService,
    CheckpointBuilder,
    CheckpointVerifier,
)
from engram.metadata.physical.services import (
    ChunkPlacementService,
    ShardPlacementService,
    ShardCommitmentMetadataService,
    GenerationLifecycleService,
    GenerationManifestService,
    StorageReceiptService,
    GenerationShardService,
)
from engram.metadata.mmr.services import MMRMetadataService


from .config import ApplicationConfig
from .context import ApplicationContext
from .services.version_commit import (
    VersionCommitCoordinator,
)
from .services.pending_version_admission import VersionAdmissionCoordinator
from .services.encrypted_chunk_ingestion import EncryptedChunkIngestionService
from .services.chunk_metadata_publisher import ChunkMetadataPublisher
from .generation import (
    GenerationCoordinator,
    GenerationManager,
)
from .generation.seal_policy import GenerationSealPolicy
from .generation.lifecycle import GenerationLifecycleCoordinator
from .generation.distribution import (
    ShardDistributionService,
    MetadataShardPlacementWriter,
    MetadataGenerationDistributionLifecycle,
    MetadataGenerationDistributionReader,
    StorageBackendEncodedShardReader,
    InMemoryStorageNodeDirectory,
    ChallengeContextStorageChallengeIssuer,
)
from .generation.availability import (
    GenerationAvailabilityService,
    MetadataGenerationAvailabilityReader,
    MetadataGenerationAvailabilityLifecycle,
)
from .generation.workflow import (
    GenerationWorkflowCoordinator,
)
from .challenge import ChallengeContextBuilder
from .version.lifecycle import (
    PendingVersionStorageCoordinator,
    PendingVersionCommitCoordinator,
    PendingVersionFailureCoordinator,
)
from .verification import (
    StorageSubmissionVerifier,
    VersionSignatureVerifier,
    StorageReceiptVerifier,
    ChunkAvailabilityChecker,
    EncryptedChunkRootVerifier,
)
from .resolution import VersionChunkRefResolver
from .coordination import ObjectLockManager
from .registry import PendingChunkRegistry
from .generation.distribution.infrastructure_adapters import ChallengeChainContext

from .resolution.pending_chunk_source_resolver import (
    PendingChunkSourceResolver,
)
from .staging import (
    SubmissionStagingService,
    ChunkMetadataFactory,
    StagedChunkMetadataResolver,
)
from .version.availability.service import (
    VersionPhysicalReadinessService,
)
from .orchestration import ApplicationOrchestrator


class ApplicationFactory:
    """Composition root for the ENGRAM Application layer."""

    @staticmethod
    def create(
        config: ApplicationConfig,
        nodes: tuple[StorageNodeClient, ...],
    ) -> ApplicationContext:
        if not isinstance(config, ApplicationConfig):
            raise TypeError("config must be an ApplicationConfig")

        db = MetadataDB(config.metadata_path)
        try:
            # Processor
            erasure_encoder = ReedSolomonEncoder()
            local_backend = FilesystemStorageBackend(config=config.local_storage_config)
            local_shards_storage = StorageProcessor(local_backend)

            # Infrastructure
            staging_store = LocalSubmissionStagingStore(config.submission_staging_path)
            generation_buffer_factory = GenerationBufferFactory(
                config.generation_buffer_path
            )
            submission_staging = SubmissionStagingService(staging_store)

            # Commitment service
            version_commitment_service = VersionCommitmentService()
            snapshot_commitment_service = SnapshotCommitmentService()
            generation_commitment_service = GenerationCommitmentService()
            shard_commitment_service = ShardCommitmentService()
            encrypted_chunk_commitment_service = EncryptedChunkCommitmentService()

            # ZK proof verifier
            verifier_artifact_manager = CircuitArtifactManager(
                artifact_root=config.verifier_artifact_root,
                role=CircuitArtifactRole.VERIFIER,
            )
            post_verifier = ShardPoStVerifier(
                artifact_manager=verifier_artifact_manager,
                circuit=config.network_circuit_config,
                setup_id="Network-dev-verifier-001",
            )

            # Repositories share the single MetadataDB owned by this context.
            object_repository = ObjectRepository(db)
            version_repository = VersionRepository(db)
            delta_repository = VersionDeltaRepository(db)
            chunk_repository = ChunkRepository(db)
            dedup_index_repository = ChunkDedupIndexRepository(db)
            index_repository = ObjectChunkIndexRepository(db)
            checkpoint_repository = CheckpointRepository(db)
            checkpoint_entry_repository = CheckpointEntryRepository(db)

            pending_version_repository = PendingVersionRepository(db)
            pending_head_repository = ObjectPendingHeadRepository(db)
            pending_chunk_source_repository = PendingChunkSourceRepository(db)
            submission_ingestion_receipt_repository = SubmissionIngestionReceiptRepository(db)
            pending_chunk_placement_repository = PendingChunkPlacementRepository(db)

            generation_manifest_entry_repository = GenerationManifestEntryRepository(db)
            generation_repository = GenerationRepository(db)
            generation_shard_repository = GenerationShardRepository(db)
            chunk_placement_repository = ChunkPlacementRepository(db)
            shard_placement_repository = ShardPlacementRepository(db)
            generation_manifest_repository = GenerationManifestRepository(db)
            storage_receipt_repository = StorageReceiptRepository(db)
            shard_commitment_repository = GenerationShardCommitmentRepository(db)
            entry_commitment_repository = GenerationShardCommitmentEntryRepository(db)

            # Metadata service
            delta_applier = DeltaApplier()

            checkpoint_builder = CheckpointBuilder(snapshot_commitment_service)
            checkpoint_verifier = CheckpointVerifier(snapshot_commitment_service)

            checkpoint_service = CheckpointService(
                objects=object_repository,
                versions=version_repository,
                index=index_repository,
                checkpoints=checkpoint_repository,
                entries=checkpoint_entry_repository,
                builder=checkpoint_builder,
                verifier=checkpoint_verifier,
                chunks=chunk_repository,
                commitment=snapshot_commitment_service,
            )

            generation_manifest_service = GenerationManifestService(
                generation_repository=generation_repository,
                manifest_repository=generation_manifest_repository,
                manifest_entry_repository=generation_manifest_entry_repository,
            )

            generation_lifecycle_service = GenerationLifecycleService(
                generation_repository=generation_repository,
                manifest_repository=generation_manifest_repository,
                manifest_entry_repository=generation_manifest_entry_repository,
                shard_repository=generation_shard_repository,
            )

            generation_shard_service = GenerationShardService(
                generation_repository=generation_repository,
                shard_repository=generation_shard_repository,
            )

            chunk_placement_service = ChunkPlacementService(
                generation_repository=generation_repository,
                manifest_entry_repository=generation_manifest_entry_repository,
                chunk_placement_repository=chunk_placement_repository,
            )

            storage_receipt_service = StorageReceiptService(
                shard_placement_repository=shard_placement_repository,
                generation_shard_repository=generation_shard_repository,
                storage_receipt_repository=storage_receipt_repository,
            )

            shard_placement_service = ShardPlacementService(
                generation_repository=generation_repository,
                generation_shard_repository=generation_shard_repository,
                shard_placement_repository=shard_placement_repository,
                storage_receipt_service=storage_receipt_service,
            )

            shard_commitment_metadata_service = ShardCommitmentMetadataService(
                generation_repository=generation_repository,
                shard_repository=generation_shard_repository,
                entry_repository=entry_commitment_repository,
                commitment_repository=shard_commitment_repository,
            )

            object_rebuilder = ObjectChunkIndexRebuilder(
                objects=object_repository,
                versions=version_repository,
                deltas=delta_repository,
                chunks=chunk_repository,
                index=index_repository,
                checkpoints=checkpoint_repository,
                checkpoint_service=checkpoint_service,
            )

            index_updater = ObjectChunkIndexUpdater(
                index_repository,
                chunk_repository,
            )
            mmr_metadata_service = MMRMetadataService(
                db,
                commitment_service=version_commitment_service,
                object_repository=object_repository,
                version_repository=version_repository,
            )

            object_lock_manager = ObjectLockManager()

            chunk_ref_resolver = VersionChunkRefResolver(
                objects=object_repository,
                versions=version_repository,
                index=index_repository,
                chunks=chunk_repository,
                rebuilder=object_rebuilder,
                pending_versions=pending_version_repository,
                pending_heads=pending_head_repository,
                commitment_service=version_commitment_service,
                delta_applier=delta_applier,
            )


            # Application service
            pending_chunk_registry = PendingChunkRegistry(
                repository=pending_chunk_source_repository,
                batch_factory=db.batch,
            )

            pending_chunk_source_resolver = PendingChunkSourceResolver(
                registry=pending_chunk_registry,
                staging_service=submission_staging,
            )

            version_signature_verifier = VersionSignatureVerifier(
                commitment_service=version_commitment_service,
            )
            storage_submission_verifier = StorageSubmissionVerifier(
                commitment_service=version_commitment_service,
            )

            pending_version_admission = VersionAdmissionCoordinator(
                db,
                pending_version_repository=pending_version_repository,
                pending_head_repository=pending_head_repository,
                version_repository=version_repository,
                object_repository=object_repository,
                commitment_service=version_commitment_service,
                version_signature_verifier=version_signature_verifier,
                storage_submission_verifier=storage_submission_verifier,
                lock_manager=object_lock_manager,
                chunk_ref_resolver=chunk_ref_resolver,
                delta_applier=delta_applier,
            )

            encrypted_chunk_root_verifier = EncryptedChunkRootVerifier(
                commitment_service=encrypted_chunk_commitment_service
            )

            chunk_availability_checker = ChunkAvailabilityChecker(
                chunk_placement_service=chunk_placement_service,
                generation_repository=generation_repository,
                pending_chunk_source_resolver=pending_chunk_source_resolver,
            )

            generation_coordinator = GenerationCoordinator(
                database=db,
                generation_repository=generation_repository,
                lifecycle_service=generation_lifecycle_service,
                buffer_factory=generation_buffer_factory,
                data_shards=config.data_shards,
                total_shards=config.total_shards,
                manifest_repository=generation_manifest_repository,
                ingestion_receipt_repository=submission_ingestion_receipt_repository,
                pending_chunk_placement_repository=pending_chunk_placement_repository,
            )

            generation_coordinator.initialize()

            generation_lifecycle = GenerationLifecycleCoordinator(
                generation_coordinator=generation_coordinator,
                seal_policy=GenerationSealPolicy(config.generation_seal_policy),
            )

            generation_manager = GenerationManager(
                database=db,
                coordinator=generation_coordinator,
                generation_repository=generation_repository,
                lifecycle_service=generation_lifecycle_service,
                manifest_service=generation_manifest_service,
                commitment_service=generation_commitment_service,
                chunk_placement_service=chunk_placement_service,
                erasure_encoder=erasure_encoder,
                storage_processor=local_shards_storage,
                shard_service=generation_shard_service,
                shard_commitment_service=shard_commitment_service,
                shard_commitment_metadata_service=shard_commitment_metadata_service,
            )

            distribution_lifecycle_adapter = MetadataGenerationDistributionLifecycle(
                database=db,
                lifecycle_service=generation_lifecycle_service,
            )

            distribution_placement_writer_adapter = MetadataShardPlacementWriter(
                database=db,
                placement_service=shard_placement_service,
                receipt_service=storage_receipt_service,
            )

            distribution_generation_adapter = MetadataGenerationDistributionReader(
                database=db,
                lifecycle_service=generation_lifecycle_service,
                shard_service=generation_shard_service,
            )

            distribution_shard_reader_adapter = StorageBackendEncodedShardReader(
                backend=local_backend,
                shard_repository=generation_shard_repository,
            )

            challenge_context_builder = ChallengeContextBuilder(
                shard_commitment_metadata_service
            )

            challenge_issuer = ChallengeContextStorageChallengeIssuer(
                context_builder=challenge_context_builder,
                circuit_config=config.network_circuit_config,
                chain_context_provider=lambda p, s: ChallengeChainContext(
                    1, "block"
                ),  # mock chain context
            )

            node_public_keys: dict[str, bytes] = {}

            for node in nodes:
                node_id = node.identity.node_id

                if node_id in node_public_keys:
                    raise ValueError(f"Duplicate storage node ID: {node_id}")

                node_public_keys[node_id] = node.public_key

            node_directory = InMemoryStorageNodeDirectory(nodes=nodes)

            receipt_verifier = StorageReceiptVerifier(
                node_public_keys=node_public_keys,
                shard_post_verifier=post_verifier,
            )

            shard_distribution = ShardDistributionService(
                generation_reader=distribution_generation_adapter,
                shard_reader=distribution_shard_reader_adapter,
                node_directory=node_directory,
                challenge_issuer=challenge_issuer,
                receipt_verifier=receipt_verifier,
                placement_reader=shard_placement_service,
                placement_writer=distribution_placement_writer_adapter,
                generation_lifecycle=distribution_lifecycle_adapter,
            )

            availability_reader_adapter = MetadataGenerationAvailabilityReader(
                lifecycle_service=generation_lifecycle_service,
                placement_service=shard_placement_service,
            )
            availability_lifecycle_adapter = MetadataGenerationAvailabilityLifecycle(
                database=db,
                lifecycle_service=generation_lifecycle_service,
            )
            generation_availability = GenerationAvailabilityService(
                reader=availability_reader_adapter,
                lifecycle=availability_lifecycle_adapter,
            )

            chunk_factory = ChunkMetadataFactory()
            staged_metadata_resolver = StagedChunkMetadataResolver(
                source_repository=pending_chunk_source_repository,
                staging_service=submission_staging,
            )

            chunk_metadata_publisher = ChunkMetadataPublisher(
                database=db,
                manifest_service=generation_manifest_service,
                staged_metadata_resolver=staged_metadata_resolver,
                metadata_factory=chunk_factory,
                chunk_repository=chunk_repository,
                dedup_index_repository=dedup_index_repository,
            )

            generation_workflow = GenerationWorkflowCoordinator(
                processing=generation_manager,
                state_reader=availability_reader_adapter,
                distribution=shard_distribution,
                availability=generation_availability,
                chunk_metadata_publisher=chunk_metadata_publisher,
            )

            physical_readiness = VersionPhysicalReadinessService(
                chunk_ref_resolver=chunk_ref_resolver,
                chunk_placement_service=chunk_placement_service,
                generation_repository=generation_repository,
                shard_placement_service=shard_placement_service,
                delta_applier=delta_applier,
            )

            encrypted_chunk_ingestion = EncryptedChunkIngestionService(
                db=db,
                root_verifier=encrypted_chunk_root_verifier,
                availability_checker=chunk_availability_checker,
                staging_service=submission_staging,
                pending_chunk_registry=pending_chunk_registry,
                pending_version_repository=pending_version_repository,
                lock_manager=object_lock_manager,
                generation_manager=generation_coordinator,
            )

            version_commit = VersionCommitCoordinator(
                db,
                physical_readiness,
                commitment_service=version_commitment_service,
                object_repository=object_repository,
                version_repository=version_repository,
                delta_repository=delta_repository,
                index_updater=index_updater,
                mmr_metadata_service=mmr_metadata_service,
                lock_manager=object_lock_manager,
                pending_version_repository=pending_version_repository,
                pending_head_repository=pending_head_repository,
            )

            pending_version_commit = PendingVersionCommitCoordinator(
                objects=object_repository,
                pending_versions=pending_version_repository,
                version_commit=version_commit,
            )

            pending_version_storage = PendingVersionStorageCoordinator(
                db,
                manifest_entries=GenerationManifestEntryRepository(db),
                pending_versions=pending_version_repository,
                objects=object_repository,
                physical_readiness=physical_readiness,
                lock_manager=object_lock_manager,
            )

            pending_version_failure = PendingVersionFailureCoordinator(
                db,
                objects=object_repository,
                pending_versions=pending_version_repository,
                pending_heads=pending_head_repository,
                lock_manager=object_lock_manager,
                pending_chunk_registry=pending_chunk_registry,
            )

            orchestrator = ApplicationOrchestrator(
                version_admission=pending_version_admission,
                encrypted_chunk_ingestion=encrypted_chunk_ingestion,
                generation_coordinator=generation_coordinator,
                generation_lifecycle=generation_lifecycle,
                generation_workflow=generation_workflow,
                pending_version_storage=pending_version_storage,
                pending_version_commit=pending_version_commit,
                pending_version_failure=pending_version_failure,
            )

            return ApplicationContext(
                db=db,
                version_commit=version_commit,
                version_signature_verifier=version_signature_verifier,
                storage_submission_verifier=storage_submission_verifier,
                version_admission=pending_version_admission,
                submission_staging=submission_staging,
                encrypted_chunk_ingestion=encrypted_chunk_ingestion,
                pending_chunk_registry=pending_chunk_registry,
                pending_chunk_source_resolver=pending_chunk_source_resolver,
                pending_version_repository=pending_version_repository,
                object_lock_manager=object_lock_manager,
                pending_version_storage=pending_version_storage,
                pending_version_commit=pending_version_commit,
                pending_version_failure=pending_version_failure,
                generation_coordinator=generation_coordinator,
                generation_lifecycle=generation_lifecycle,
                generation_manager=generation_manager,
                shard_distribution=shard_distribution,
                generation_availability=generation_availability,
                generation_workflow=generation_workflow,
                orchestrator=orchestrator,
            )
        except Exception:
            db.close()
            raise
