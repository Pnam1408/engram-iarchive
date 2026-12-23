"""Ports consumed by :class:`GenerationWorkflowCoordinator`."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, runtime_checkable

from engram.metadata.physical.models import Generation

from .models import GenerationAvailabilityResult

if TYPE_CHECKING:
    from engram.application.generation.manager import (
        GenerationEncodingResult,
        GenerationManifestFinalizationResult,
        GenerationShardCommitmentResult,
    )
    from engram.application.generation.distribution.models import (
        ShardDistributionExecution,
    )


@runtime_checkable
class ChunkMetadataPublicationPort(Protocol):
    def publish(
        self,
        generation: Generation,
    ) -> None:
        """Publish logical Chunk metadata for an AVAILABLE Generation."""
        ...


@runtime_checkable
class GenerationProcessingPort(Protocol):
    """Manifest, encoding, and commitment operations supplied by GenerationManager."""

    def finalize_manifest(
        self, generation_id: str
    ) -> GenerationManifestFinalizationResult: ...

    def encode_generation(self, generation_id: str) -> GenerationEncodingResult: ...

    def commit_shards(
        self,
        generation_id: str,
        *,
        encoding: GenerationEncodingResult,
    ) -> GenerationShardCommitmentResult: ...


@runtime_checkable
class GenerationStateReaderPort(Protocol):
    """Read the authoritative Generation lifecycle state for resume decisions."""

    def get_generation(self, generation_id: str) -> Generation | None: ...


@runtime_checkable
class ShardDistributionPort(Protocol):
    """Distribute encoded shards and resume incomplete Placement work.

    This contract intentionally matches ``ShardDistributionService.distribute``
    instead of introducing a second distribute/resume API.
    """

    def distribute(self, generation_id: str) -> ShardDistributionExecution: ...


@runtime_checkable
class GenerationAvailabilityPort(Protocol):
    """Evaluate persisted VERIFIED Placements and apply the lifecycle outcome."""

    def evaluate(self, generation_id: str) -> GenerationAvailabilityResult: ...
