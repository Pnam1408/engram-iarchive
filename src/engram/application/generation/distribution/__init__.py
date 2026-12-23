"""Shard distribution contracts and metadata adapters."""

from .adapters import (
    DistributionMetadataAdapterError,
    GenerationDistributionStateError,
    MetadataGenerationDistributionLifecycle,
    MetadataShardPlacementWriter,
    MetadataGenerationDistributionReader,
    PlacementConflictError,
    PlacementStateError,
)
from .models import (
    NodeSelectionRequest,
    ShardDistributionAttempt,
    ShardDistributionExecution,
)
from .service import ShardDistributionError, ShardDistributionService
from .infrastructure_adapters import (
    ChallengeChainContext,
    ChallengeContextStorageChallengeIssuer,
    DistributionAdapterError,
    EncodedShardIntegrityError,
    EncodedShardNotFoundError,
    InMemoryStorageNodeDirectory,
    NoEligibleStorageNodeError,
    StorageBackendEncodedShardReader,
    StorageChallengeIssuanceError,
    StorageNodeRegistrationError,
)
from .ports import (
    DistributionGenerationReaderPort,
    EncodedShardReaderPort,
    GenerationDistributionLifecyclePort,
    ShardPlacementReaderPort,
    ShardPlacementWriterPort,
    StorageChallengeIssuerPort,
    StorageNodeDirectoryPort,
    StorageReceiptVerifierPort,
)

__all__ = [
    "ChallengeChainContext",
    "ChallengeContextStorageChallengeIssuer",
    "DistributionAdapterError",
    "DistributionGenerationReaderPort",
    "EncodedShardIntegrityError",
    "EncodedShardNotFoundError",
    "InMemoryStorageNodeDirectory",
    "DistributionMetadataAdapterError",
    "EncodedShardReaderPort",
    "GenerationDistributionLifecyclePort",
    "GenerationDistributionStateError",
    "MetadataGenerationDistributionLifecycle",
    "MetadataShardPlacementWriter",
    "MetadataGenerationDistributionReader",
    "NoEligibleStorageNodeError",
    "NodeSelectionRequest",
    "PlacementConflictError",
    "PlacementStateError",
    "ShardDistributionAttempt",
    "ShardDistributionExecution",
    "ShardDistributionError",
    "ShardDistributionService",
    "ShardPlacementReaderPort",
    "ShardPlacementWriterPort",
    "StorageBackendEncodedShardReader",
    "StorageChallengeIssuanceError",
    "StorageChallengeIssuerPort",
    "StorageNodeDirectoryPort",
    "StorageNodeRegistrationError",
    "StorageReceiptVerifierPort",
]
