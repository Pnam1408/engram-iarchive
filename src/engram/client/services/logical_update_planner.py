"""Compose chunk resolution, sequence diffing, and Version signing."""

from __future__ import annotations

from time import time_ns
from typing import Callable
from uuid import uuid4

from engram.client.models import (
    ClientObjectState,
    LogicalUpdatePlan,
    UpdateRequest,
    UpdateStrategyType,
)
from engram.metadata.logical.services import SequenceDiffPlanner, VersionBuilder, VersionSigner

from .chunk_resolution_service import ChunkResolutionService


class LogicalUpdatePlanningError(RuntimeError):
    """Base error raised while constructing a logical update plan."""


class LogicalHeadMismatchError(LogicalUpdatePlanningError):
    """The request's expected head does not match the supplied Client state."""


class LogicalUpdateIntegrityError(LogicalUpdatePlanningError):
    """Resolved chunks or generated identifiers violate logical invariants."""


class ClientLogicalUpdatePlanner:
    """Build an immutable LogicalUpdatePlan without mutating repositories."""

    def __init__(
        self,
        chunk_resolution_service: ChunkResolutionService,
        sequence_diff_planner: SequenceDiffPlanner,
        version_builder: VersionBuilder,
        *,
        version_id_factory: Callable[[], str] | None = None,
        clock_ms: Callable[[], int] | None = None,
    ) -> None:
        for name, dependency in (("chunk_resolution_service", chunk_resolution_service),
                                 ("sequence_diff_planner", sequence_diff_planner),
                                 ("version_builder", version_builder)):
            if dependency is None:
                raise TypeError(f"{name} is required")
        if not callable(getattr(chunk_resolution_service, "resolve", None)):
            raise TypeError("chunk_resolution_service must provide resolve()")
        if not callable(getattr(sequence_diff_planner, "plan", None)):
            raise TypeError("sequence_diff_planner must provide plan()")
        if not callable(getattr(version_builder, "build", None)):
            raise TypeError("version_builder must provide build()")
        self._chunk_resolution = chunk_resolution_service
        self._sequence_diff = sequence_diff_planner
        self._version_builder = version_builder
        self._version_id_factory = version_id_factory or (lambda: str(uuid4()))
        self._clock_ms = clock_ms or (lambda: time_ns() // 1_000_000)

    def plan(
        self,
        request: UpdateRequest,
        state: ClientObjectState | None,
        *,
        signer: VersionSigner,
    ) -> LogicalUpdatePlan:
        if not isinstance(request, UpdateRequest):
            raise TypeError("request must be an UpdateRequest")
        if state is not None and not isinstance(state, ClientObjectState):
            raise TypeError("state must be a ClientObjectState or None")
        if state is not None and state.object_id != request.object_id:
            raise LogicalHeadMismatchError("Client state belongs to another Object")

        if state is None:
            head_version = None
            current_refs = ()
            head_sequence = 0
            head_version_id = None
        else:
            head_version = state.logical_head_version
            current_refs = state.logical_head_chunk_refs
            head_sequence = state.logical_head_sequence
            head_version_id = head_version.version_id if head_version else None

        if request.expected_head_sequence != head_sequence:
            raise LogicalHeadMismatchError(
                f"Expected logical head sequence {request.expected_head_sequence}, "
                f"but current sequence is {head_sequence}"
            )

        # Resolve only the bytes supplied by the request. APPEND means appended
        # bytes; SPARSE_UPDATE means the complete replacement Object content.
        resolution = self._chunk_resolution.resolve(request)
        occurrence_ids = tuple(item.chunk_id for item in resolution.occurrences)

        if request.strategy is UpdateStrategyType.APPEND:
            target_chunk_ids = tuple(ref.chunk_id for ref in current_refs) + occurrence_ids
        elif request.strategy is UpdateStrategyType.SPARSE_UPDATE:
            target_chunk_ids = occurrence_ids
        else:  # Defensive against future enum extensions.
            raise LogicalUpdatePlanningError(f"Unsupported update strategy: {request.strategy!r}")

        # A freshly allocated physical ChunkID must not alias an existing logical
        # ChunkID. Such an alias would make LCS incorrectly retain an old ChunkRef.
        existing_ids = {ref.chunk_id for ref in current_refs}
        allocated_ids = {item.chunk_metadata.chunk_id for item in resolution.new_chunks}
        if existing_ids & allocated_ids:
            raise LogicalUpdateIntegrityError(
                "NewChunk ChunkID collides with a ChunkID in the current logical head"
            )

        version_id = self._version_id_factory()
        created_at = self._clock_ms()
        next_sequence = head_sequence + 1
        diff_plan = self._sequence_diff.plan(
            current_refs,
            target_chunk_ids,
            object_id=request.object_id,
            version_id=version_id,
            sequence=next_sequence,
            created_at=created_at,
        )
        build_result = self._version_builder.build(
            object_id=request.object_id,
            head_sequence=head_sequence,
            head_version_id=head_version_id,
            parent_version=head_version,
            delta=diff_plan.delta,
            signer=signer,
        )

        return LogicalUpdatePlan(
            version=build_result.version,
            delta=build_result.delta,
            previous_chunk_refs=current_refs,
            resulting_chunk_refs=diff_plan.resulting_chunk_refs,
            chunk_resolution=resolution,
            strategy=request.strategy,
        )
