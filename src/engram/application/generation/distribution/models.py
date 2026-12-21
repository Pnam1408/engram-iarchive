"""Immutable models for shard-distribution requests and outcomes."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


def _require_non_empty_string(name: str, value: object) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")


def _require_non_negative_int(name: str, value: object) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")


@dataclass(frozen=True, slots=True)
class NodeSelectionRequest:
    """Constraints for selecting a node for one GenerationShard copy."""

    generation_id: str
    shard_index: int
    excluded_node_ids: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        _require_non_empty_string("generation_id", self.generation_id)
        _require_non_negative_int("shard_index", self.shard_index)
        if not isinstance(self.excluded_node_ids, frozenset):
            raise TypeError("excluded_node_ids must be a frozenset")
        if any(not isinstance(item, str) or not item.strip() for item in self.excluded_node_ids):
            raise ValueError("excluded_node_ids must contain non-empty node IDs")


class DistributionAttemptStatus(StrEnum):
    PENDING = "pending"
    STORED = "stored"
    VERIFIED = "verified"
    LOST = "lost"
    FAILED = "failed"
    SKIPPED = "skipped"


@dataclass(frozen=True, slots=True)
class ShardDistributionAttempt:
    """Outcome for one placement; evidence itself remains in Receipt metadata."""

    generation_id: str
    shard_index: int
    placement_id: str | None
    node_id: str | None
    status: DistributionAttemptStatus
    error_code: str | None = None
    error_message: str | None = None

    def __post_init__(self) -> None:
        _require_non_empty_string("generation_id", self.generation_id)
        _require_non_negative_int("shard_index", self.shard_index)
        if self.placement_id is not None:
            _require_non_empty_string("placement_id", self.placement_id)
        if self.node_id is not None:
            _require_non_empty_string("node_id", self.node_id)
        if not isinstance(self.status, DistributionAttemptStatus):
            raise TypeError("status must be a DistributionAttemptStatus")
        if self.status is DistributionAttemptStatus.FAILED:
            if not self.error_code or not self.error_message:
                raise ValueError("FAILED attempt requires error_code and error_message")
        elif self.error_code is not None or self.error_message is not None:
            raise ValueError("error details are only valid for FAILED attempts")


@dataclass(frozen=True, slots=True)
class ShardDistributionExecution:
    """Detailed result of one distribution invocation."""

    generation_id: str
    total_shards: int
    attempts: tuple[ShardDistributionAttempt, ...]

    def __post_init__(self) -> None:
        _require_non_empty_string("generation_id", self.generation_id)
        if isinstance(self.total_shards, bool) or not isinstance(self.total_shards, int) or self.total_shards <= 0:
            raise ValueError("total_shards must be a positive integer")
        if not isinstance(self.attempts, tuple):
            raise TypeError("attempts must be a tuple")
        if any(not isinstance(item, ShardDistributionAttempt) for item in self.attempts):
            raise TypeError("attempts must contain ShardDistributionAttempt values")
        if any(item.generation_id != self.generation_id for item in self.attempts):
            raise ValueError("all attempts must belong to the execution Generation")
        if any(item.shard_index >= self.total_shards for item in self.attempts):
            raise ValueError("attempt contains an out-of-range shard index")

    @property
    def created_placements(self) -> int:
        return sum(item.placement_id is not None for item in self.attempts)

    @property
    def stored_placements(self) -> int:
        return sum(item.status in {DistributionAttemptStatus.STORED, DistributionAttemptStatus.VERIFIED} for item in self.attempts)

    @property
    def verified_placements(self) -> int:
        return sum(item.status is DistributionAttemptStatus.VERIFIED for item in self.attempts)

    @property
    def pending_placements(self) -> int:
        return sum(item.status is DistributionAttemptStatus.PENDING for item in self.attempts)

    @property
    def failed_placements(self) -> int:
        return sum(item.status is DistributionAttemptStatus.FAILED for item in self.attempts)

