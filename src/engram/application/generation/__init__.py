"""Application-level Generation coordination and management."""

from .coordinator import (
    ActiveGeneration,
    CoordinatorState,
    GenerationBufferFactory,
    GenerationBufferMissingError,
    GenerationBufferUnavailableError,
    GenerationCoordinator,
    GenerationCoordinatorError,
    GenerationInvariantError,
    GenerationSealPendingError,
)
from .manager import (
    GenerationBufferIntegrityError,
    GenerationEncodingIntegrityError,
    GenerationEncodingResult,
    GenerationShardCommitmentIntegrityError,
    GenerationShardCommitmentResult,
    GenerationManifestConflictError,
    GenerationManager,
    GenerationManagerError,
    GenerationManifestFinalizationResult,
    GenerationNotFoundError,
    GenerationStateError,
)

__all__ = [
    "ActiveGeneration",
    "CoordinatorState",
    "GenerationBufferFactory",
    "GenerationBufferMissingError",
    "GenerationBufferUnavailableError",
    "GenerationCoordinator",
    "GenerationCoordinatorError",
    "GenerationInvariantError",
    "GenerationSealPendingError",
    "GenerationManager",
    "GenerationManagerError",
    "GenerationNotFoundError",
    "GenerationStateError",
    "GenerationBufferIntegrityError",
    "GenerationEncodingIntegrityError",
    "GenerationEncodingResult",
    "GenerationShardCommitmentIntegrityError",
    "GenerationShardCommitmentResult",
    "GenerationManifestConflictError",
    "GenerationManifestFinalizationResult",
]

from .lifecycle import GenerationLifecycleCoordinator, GenerationLifecycleResult

__all__ += ["GenerationLifecycleCoordinator", "GenerationLifecycleResult"]
