from __future__ import annotations

from engram.metadata.logical.services.delta_applier import DeltaApplier, DeltaApplyError
from engram.metadata.logical.services.version_builder import VersionBuildResult
from engram.metadata.physical import GenerationStatus

from engram.application.resolution.version_chunk_ref_resolver import (
    VersionChunkRefResolver,
    VersionChunkRefResolution,
)
from engram.metadata.physical.repositories.generations import GenerationRepository
from engram.metadata.physical.services.chunk_placement import ChunkPlacementService
from engram.metadata.physical.services.shard_placement import ShardPlacementService

from .models import (
    ChunkRefReadiness,
    GenerationReadiness,
    VersionAvailabilitySource,
    VersionPhysicalReadinessResult,
)


class VersionPhysicalReadinessError(RuntimeError):
    """Base error for Version physical-readiness evaluation."""


class VersionPhysicalReadinessIntegrityError(VersionPhysicalReadinessError):
    """Logical-to-physical metadata is inconsistent."""


class VersionPhysicalReadinessService:
    """Resolve a Version's complete ChunkRef set and verify physical recoverability.

    Generation status is descriptive/cached lifecycle metadata, not the source
    of truth for this decision. A Generation is a usable source only when its
    persisted shard placements and receipt evidence expose at least k distinct
    VERIFIED shard indices.
    """

    _NOT_DISTRIBUTED = frozenset(
        {
            GenerationStatus.OPEN,
            GenerationStatus.SEALED,
            GenerationStatus.ENCODING,
            GenerationStatus.ENCODED,
            GenerationStatus.FAILED,
        }
    )

    def __init__(
        self,
        *,
        chunk_ref_resolver: VersionChunkRefResolver,
        chunk_placement_service: ChunkPlacementService,
        generation_repository: GenerationRepository,
        shard_placement_service: ShardPlacementService,
        delta_applier: DeltaApplier | None = None,
    ) -> None:
        deps = (
            (
                "chunk_ref_resolver",
                chunk_ref_resolver,
                ("resolve_committed", "resolve_pending"),
            ),
            (
                "chunk_placement_service",
                chunk_placement_service,
                ("list_for_chunk", "validate"),
            ),
            ("generation_repository", generation_repository, ("get",)),
            (
                "shard_placement_service",
                shard_placement_service,
                ("get_availability_snapshot",),
            ),
        )
        for name, dep, methods in deps:
            if dep is None:
                raise TypeError(f"{name} is required")
            for method in methods:
                if not callable(getattr(dep, method, None)):
                    raise TypeError(f"{name} must provide {method}(...)")
        self._resolver = chunk_ref_resolver
        self._chunk_placements = chunk_placement_service
        self._generations = generation_repository
        self._shard_placements = shard_placement_service
        self._delta_applier = delta_applier or DeltaApplier()

    def evaluate_committed(
        self, object_id: str, sequence: int
    ) -> VersionPhysicalReadinessResult:
        resolution = self._resolver.resolve_committed(object_id, sequence)
        return self._evaluate_resolution(
            resolution, VersionAvailabilitySource.COMMITTED
        )

    def evaluate_pending(
        self, object_id: str, sequence: int
    ) -> VersionPhysicalReadinessResult:
        resolution = self._resolver.resolve_pending(object_id, sequence)
        return self._evaluate_resolution(resolution, VersionAvailabilitySource.PENDING)

    def evaluate_build_result(
        self, result: VersionBuildResult
    ) -> VersionPhysicalReadinessResult:
        """Evaluate the candidate Version before VersionCommitCoordinator commits it."""
        if not isinstance(result, VersionBuildResult):
            raise TypeError("result must be a VersionBuildResult")
        version, delta = result.version, result.delta
        if (
            version.object_id != delta.object_id
            or version.version_id != delta.version_id
            or version.sequence != delta.sequence
        ):
            raise VersionPhysicalReadinessIntegrityError(
                "VersionBuildResult Version/Delta identity mismatch"
            )
        if version.sequence == 1:
            parent_refs = ()
        else:
            parent = self._resolver.resolve_committed(
                version.object_id, version.sequence - 1
            )
            parent_refs = parent.refs
        try:
            refs = self._delta_applier.apply(parent_refs, delta)
        except DeltaApplyError as exc:
            raise VersionPhysicalReadinessIntegrityError(
                "Cannot construct candidate Version ChunkRef state"
            ) from exc
        return self._evaluate_refs(
            object_id=version.object_id,
            version_id=version.version_id,
            sequence=version.sequence,
            refs=refs,
            source=VersionAvailabilitySource.BUILD_RESULT,
        )

    def is_ready(self, result: VersionBuildResult) -> bool:
        """Adapter for VersionCommitCoordinator.PhysicalReadinessChecker."""
        return self.evaluate_build_result(result).is_ready

    def _evaluate_resolution(
        self, resolution, source
    ) -> VersionPhysicalReadinessResult:
        return self._evaluate_refs(
            object_id=resolution.object_id,
            version_id=resolution.version_id,
            sequence=resolution.sequence,
            refs=resolution.refs,
            source=source,
        )

    def _evaluate_refs(self, *, object_id, version_id, sequence, refs, source):
        generation_cache: dict[str, GenerationReadiness] = {}
        ref_results = []
        for ref in refs:
            placements = self._chunk_placements.list_for_chunk(object_id, ref.chunk_id)
            source_ids = []
            recoverable_ids = []
            generation_results = []
            seen = set()
            for placement in placements:
                if placement.generation_id in seen:
                    raise VersionPhysicalReadinessIntegrityError(
                        "Duplicate ChunkPlacement for one Chunk/Generation"
                    )
                seen.add(placement.generation_id)
                self._chunk_placements.validate(placement.placement_id)
                generation = self._generations.get(placement.generation_id)
                if generation is None:
                    raise VersionPhysicalReadinessIntegrityError(
                        "ChunkPlacement references a missing Generation"
                    )
                source_ids.append(generation.generation_id)
                readiness = generation_cache.get(generation.generation_id)
                if readiness is None:
                    readiness = self._evaluate_generation(generation)
                    generation_cache[generation.generation_id] = readiness
                generation_results.append(readiness)
                if readiness.recoverable:
                    recoverable_ids.append(generation.generation_id)

            available = bool(recoverable_ids)
            reason = (
                None
                if available
                else (
                    "no_chunk_placement"
                    if not placements
                    else "no_recoverable_generation"
                )
            )
            ref_results.append(
                ChunkRefReadiness(
                    chunk_ref_id=ref.chunk_ref_id,
                    chunk_id=ref.chunk_id,
                    available=available,
                    source_generation_ids=tuple(source_ids),
                    recoverable_generation_ids=tuple(recoverable_ids),
                    generations=tuple(generation_results),
                    reason=reason,
                )
            )

        available_count = sum(item.available for item in ref_results)
        total = len(ref_results)
        return VersionPhysicalReadinessResult(
            object_id=object_id,
            version_id=version_id,
            sequence=sequence,
            source=source,
            total_chunk_refs=total,
            available_chunk_refs=available_count,
            unavailable_chunk_refs=total - available_count,
            is_ready=(available_count == total),
            chunk_refs=tuple(ref_results),
        )

    def _evaluate_generation(self, generation) -> GenerationReadiness:
        if generation.status in self._NOT_DISTRIBUTED:
            verified_count = 0
        else:
            snapshot = self._shard_placements.get_availability_snapshot(
                generation.generation_id
            )
            if snapshot.generation_id != generation.generation_id:
                raise VersionPhysicalReadinessIntegrityError(
                    "Shard availability snapshot belongs to another Generation"
                )
            indices = snapshot.verified_shard_indices
            if any(index >= generation.total_shards for index in indices):
                raise VersionPhysicalReadinessIntegrityError(
                    "Shard availability snapshot contains an out-of-range index"
                )
            verified_count = len(indices)
        return GenerationReadiness(
            generation_id=generation.generation_id,
            data_shards=generation.data_shards,
            total_shards=generation.total_shards,
            verified_shard_count=verified_count,
            recoverable=verified_count >= generation.data_shards,
            generation_status=generation.status.value,
        )
