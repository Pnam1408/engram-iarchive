"""Immutable result models shared by the Generation workflow contracts.

These models describe one invocation's outcome. Persisted Generation,
Placement, Receipt, and commitment metadata remain the source of truth; this
module intentionally does not introduce a second persisted workflow state.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from engram.metadata.physical import GenerationStatus, ShardAvailabilitySnapshot


class GenerationWorkflowStage(StrEnum):
    """Ordered application stages in the sealed-Generation pipeline."""

    MANIFEST_FINALIZATION = "manifest_finalization"
    ERASURE_ENCODING = "erasure_encoding"
    SHARD_COMMITMENT = "shard_commitment"
    SHARD_DISTRIBUTION = "shard_distribution"
    AVAILABILITY_EVALUATION = "availability_evaluation"
    CHUNK_METADATA_PUBLICATION = "chunk_metadata_publication"


@dataclass(frozen=True, slots=True)
class ShardDistributionResult:
    """Summary of distribution work; detailed evidence lives in metadata."""

    generation_id: str
    total_shards: int
    created_placements: int
    stored_placements: int
    verified_placements: int
    pending_placements: int
    failed_placements: int

    def __post_init__(self) -> None:
        if not isinstance(self.generation_id, str) or not self.generation_id.strip():
            raise ValueError("generation_id must be a non-empty string")
        for name in (
            "total_shards",
            "created_placements",
            "stored_placements",
            "verified_placements",
            "pending_placements",
            "failed_placements",
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        if self.total_shards <= 0:
            raise ValueError("total_shards must be positive")
        if self.verified_placements > self.stored_placements:
            raise ValueError("verified_placements cannot exceed stored_placements")
        if self.stored_placements > self.created_placements:
            raise ValueError("stored_placements cannot exceed created_placements")
        if self.pending_placements > self.created_placements:
            raise ValueError("pending_placements cannot exceed created_placements")
        # A distribution attempt may fail before a Placement can be created
        # (for example, when no eligible Storage Node is available). Therefore
        # failed_placements may include failed attempts without a placement ID.


@dataclass(frozen=True, slots=True)
class GenerationAvailabilityResult:
    """Availability decision derived from persisted VERIFIED placements."""

    generation_id: str
    data_shards: int
    total_shards: int
    snapshot: ShardAvailabilitySnapshot
    status: GenerationStatus

    def __post_init__(self) -> None:
        if not isinstance(self.generation_id, str) or not self.generation_id.strip():
            raise ValueError("generation_id must be a non-empty string")
        for name in ("data_shards", "total_shards"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        if self.data_shards > self.total_shards:
            raise ValueError("data_shards must not exceed total_shards")
        if not isinstance(self.snapshot, ShardAvailabilitySnapshot):
            raise TypeError("snapshot must be a ShardAvailabilitySnapshot")
        if self.snapshot.generation_id != self.generation_id:
            raise ValueError("availability snapshot belongs to another Generation")
        if not isinstance(self.status, GenerationStatus):
            raise TypeError("status must be a GenerationStatus")
        expected_indices = set(range(self.total_shards))
        if not self.snapshot.verified_shard_indices.issubset(expected_indices):
            raise ValueError("snapshot contains an out-of-range shard index")
        count = len(self.snapshot.verified_shard_indices)
        expected_status = (
            GenerationStatus.AVAILABLE
            if count == self.total_shards
            else (
                GenerationStatus.DEGRADED
                if count >= self.data_shards
                else GenerationStatus.LOST
            )
        )
        if self.status is not expected_status:
            raise ValueError(
                f"status must be {expected_status.value!r} for {count} verified shard indices"
            )

    @property
    def verified_count(self) -> int:
        return len(self.snapshot.verified_shard_indices)

    @property
    def verified_shard_indices(self) -> tuple[int, ...]:
        return tuple(sorted(self.snapshot.verified_shard_indices))


@dataclass(frozen=True, slots=True)
class GenerationWorkflowResult:
    """Outcome of processing/resuming one Generation."""

    generation_id: str
    generation_status: GenerationStatus
    completed_stages: tuple[GenerationWorkflowStage, ...]
    distribution: ShardDistributionResult | None = None
    availability: GenerationAvailabilityResult | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.generation_id, str) or not self.generation_id.strip():
            raise ValueError("generation_id must be a non-empty string")
        if not isinstance(self.generation_status, GenerationStatus):
            raise TypeError("generation_status must be a GenerationStatus")
        if not isinstance(self.completed_stages, tuple):
            raise TypeError("completed_stages must be a tuple")
        if any(
            not isinstance(stage, GenerationWorkflowStage)
            for stage in self.completed_stages
        ):
            raise TypeError("completed_stages contains an invalid stage")
        if len(set(self.completed_stages)) != len(self.completed_stages):
            raise ValueError("completed_stages must not contain duplicates")
        order = tuple(GenerationWorkflowStage)
        if (
            tuple(sorted(self.completed_stages, key=order.index))
            != self.completed_stages
        ):
            raise ValueError("completed_stages must follow workflow order")
        if (
            self.distribution is not None
            and self.distribution.generation_id != self.generation_id
        ):
            raise ValueError("distribution result belongs to another Generation")
        if (
            self.availability is not None
            and self.availability.generation_id != self.generation_id
        ):
            raise ValueError("availability result belongs to another Generation")
        if (
            self.availability is not None
            and self.availability.status is not self.generation_status
        ):
            raise ValueError("availability status must match generation_status")
