from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class VersionAvailabilitySource(StrEnum):
    COMMITTED = "committed"
    PENDING = "pending"
    BUILD_RESULT = "build_result"


@dataclass(frozen=True, slots=True)
class GenerationReadiness:
    generation_id: str
    data_shards: int
    total_shards: int
    verified_shard_count: int
    recoverable: bool
    generation_status: str


@dataclass(frozen=True, slots=True)
class ChunkRefReadiness:
    chunk_ref_id: str
    chunk_id: str
    available: bool
    source_generation_ids: tuple[str, ...]
    recoverable_generation_ids: tuple[str, ...]
    generations: tuple[GenerationReadiness, ...]
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class VersionPhysicalReadinessResult:
    object_id: str
    version_id: str
    sequence: int
    source: VersionAvailabilitySource
    total_chunk_refs: int
    available_chunk_refs: int
    unavailable_chunk_refs: int
    is_ready: bool
    chunk_refs: tuple[ChunkRefReadiness, ...]

    def __post_init__(self) -> None:
        if self.total_chunk_refs != len(self.chunk_refs):
            raise ValueError("total_chunk_refs does not match chunk_refs")
        if self.available_chunk_refs + self.unavailable_chunk_refs != self.total_chunk_refs:
            raise ValueError("ChunkRef counts do not add up")
        if self.is_ready != (self.unavailable_chunk_refs == 0):
            raise ValueError("is_ready does not match unavailable ChunkRef count")
