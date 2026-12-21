"""Evaluate and persist the recoverability of a distributed Generation."""

from __future__ import annotations

from engram.application.generation.workflow.models import GenerationAvailabilityResult
from engram.metadata.physical import GenerationStatus

from .ports import (
    GenerationAvailabilityLifecyclePort,
    GenerationAvailabilityReaderPort,
)


class GenerationAvailabilityError(RuntimeError):
    """Base error for Generation availability evaluation."""


class GenerationAvailabilityNotFoundError(GenerationAvailabilityError):
    """The requested Generation does not exist."""


class GenerationAvailabilityStateError(GenerationAvailabilityError):
    """The Generation is not in a state eligible for availability evaluation."""


class GenerationAvailabilityIntegrityError(GenerationAvailabilityError):
    """The persisted availability snapshot is inconsistent with its Generation."""


class GenerationAvailabilityService:
    """Classify a Generation using unique, receipt-validated VERIFIED shard indices.

    A duplicate placement never increases the number of available shard indices.
    This service owns the classification policy; metadata lifecycle transitions
    remain delegated to ``GenerationLifecycleService`` through the lifecycle port.
    """

    _EVALUABLE_STATES = {
        GenerationStatus.STORING,
        GenerationStatus.AVAILABLE,
        GenerationStatus.DEGRADED,
        GenerationStatus.LOST,
    }

    def __init__(
        self,
        *,
        reader: GenerationAvailabilityReaderPort,
        lifecycle: GenerationAvailabilityLifecyclePort,
    ) -> None:
        for name, dependency, methods in (
            ("reader", reader, ("get_generation", "get_availability_snapshot")),
            (
                "lifecycle",
                lifecycle,
                ("mark_available", "mark_degraded", "mark_lost"),
            ),
        ):
            if dependency is None:
                raise TypeError(f"{name} is required")
            for method in methods:
                if not callable(getattr(dependency, method, None)):
                    raise TypeError(f"{name} must provide {method}(...) ")
        self._reader = reader
        self._lifecycle = lifecycle

    def evaluate(self, generation_id: str) -> GenerationAvailabilityResult:
        """Recompute availability and persist a lifecycle transition if needed.

        Idempotent when the persisted Generation already has the computed status.
        LOST is terminal in the current lifecycle state machine: the service can
        confirm LOST again, but it will not attempt to resurrect a LOST Generation.
        """
        if not isinstance(generation_id, str) or not generation_id.strip():
            raise ValueError("generation_id must be a non-empty string")

        generation = self._reader.get_generation(generation_id)
        if generation is None:
            raise GenerationAvailabilityNotFoundError(
                f"Generation {generation_id!r} does not exist"
            )
        if generation.status not in self._EVALUABLE_STATES:
            raise GenerationAvailabilityStateError(
                f"Generation {generation_id!r} cannot be evaluated from "
                f"{generation.status.value!r}"
            )

        snapshot = self._reader.get_availability_snapshot(generation_id)
        if snapshot.generation_id != generation_id:
            raise GenerationAvailabilityIntegrityError(
                "Availability snapshot belongs to another Generation"
            )
        indices = snapshot.verified_shard_indices
        if any(index >= generation.total_shards for index in indices):
            raise GenerationAvailabilityIntegrityError(
                "Availability snapshot contains an out-of-range shard index"
            )

        verified_count = len(indices)
        if verified_count == generation.total_shards:
            target = GenerationStatus.AVAILABLE
            transition = self._lifecycle.mark_available
        elif verified_count >= generation.data_shards:
            target = GenerationStatus.DEGRADED
            transition = self._lifecycle.mark_degraded
        else:
            target = GenerationStatus.LOST
            transition = self._lifecycle.mark_lost

        if generation.status is target:
            updated = generation
        else:
            if generation.status is GenerationStatus.LOST:
                raise GenerationAvailabilityStateError(
                    "LOST is terminal; this Generation cannot be recovered by "
                    "the current lifecycle policy"
                )
            updated = transition(
                generation_id,
                generation.updated_at,
                snapshot,
            )

        if updated.generation_id != generation_id or updated.status is not target:
            raise GenerationAvailabilityIntegrityError(
                "Lifecycle adapter returned a Generation inconsistent with "
                "the computed availability"
            )

        return GenerationAvailabilityResult(
            generation_id=generation_id,
            data_shards=generation.data_shards,
            total_shards=generation.total_shards,
            snapshot=snapshot,
            status=target,
        )
