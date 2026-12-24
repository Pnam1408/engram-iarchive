"""Coordinates policy-driven and explicit Generation Buffer sealing."""

from __future__ import annotations

import time
from typing import Callable

from engram.application.generation.coordinator import (
    CoordinatorState,
    GenerationCoordinator,
)
from engram.application.generation.seal_policy import GenerationSealPolicy
from engram.application.generation.seal_policy_models import (
    GenerationBufferSnapshot,
    GenerationSealReason,
)

from .models import GenerationLifecycleResult


class GenerationLifecycleCoordinator:
    """Evaluate seal policy and freeze the active Generation Buffer.

    This component deliberately stops at Buffer sealing. Generation workflow,
    storage reconciliation and Version commit remain ApplicationOrchestrator
    responsibilities.
    """

    def __init__(
        self,
        *,
        generation_coordinator: GenerationCoordinator,
        seal_policy: GenerationSealPolicy,
        clock: Callable[[], int] | None = None,
    ) -> None:
        if generation_coordinator is None:
            raise TypeError("generation_coordinator is required")
        if not isinstance(seal_policy, GenerationSealPolicy):
            raise TypeError("seal_policy must be a GenerationSealPolicy")
        self._generation = generation_coordinator
        self._policy = seal_policy
        self._clock = clock or (lambda: time.time_ns() // 1_000_000)

    def evaluate_active_generation(self) -> GenerationLifecycleResult:
        """Seal the active Generation only when its configured policy requires it."""
        if self._generation.state is CoordinatorState.SEAL_PENDING:
            generation_id = self._generation.seal_pending_generation_id
            return GenerationLifecycleResult(
                generation_id=generation_id,
                sealed=generation_id is not None,
            )

        active = self._generation.get_active_buffer_snapshot()
        if active is None:
            return GenerationLifecycleResult(None, False)

        generation, buffer_snapshot = active
        if buffer_snapshot.entry_count == 0:
            return GenerationLifecycleResult(generation.generation_id, False)

        snapshot = GenerationBufferSnapshot(
            generation_id=generation.generation_id,
            created_at=generation.created_at,
            payload_bytes=buffer_snapshot.payload_size,
            record_count=buffer_snapshot.entry_count,
        )
        decision = self._policy.evaluate(snapshot, now_ms=self._clock())
        if not decision.should_seal:
            return GenerationLifecycleResult(generation.generation_id, False)

        self._generation.seal_buffer(generation.generation_id)
        return GenerationLifecycleResult(
            generation_id=generation.generation_id,
            sealed=True,
            reason=decision.reason,
        )

    def seal_active_generation(self) -> GenerationLifecycleResult:
        """Explicitly seal a non-empty active Generation, bypassing thresholds."""
        if self._generation.state is CoordinatorState.SEAL_PENDING:
            generation_id = self._generation.seal_pending_generation_id
            return GenerationLifecycleResult(
                generation_id=generation_id,
                sealed=generation_id is not None,
            )

        active = self._generation.get_active_buffer_snapshot()
        if active is None:
            return GenerationLifecycleResult(None, False)

        generation, buffer_snapshot = active
        if buffer_snapshot.entry_count == 0:
            return GenerationLifecycleResult(generation.generation_id, False)

        self._generation.seal_buffer(generation.generation_id)
        return GenerationLifecycleResult(
            generation_id=generation.generation_id,
            sealed=True,
            reason=GenerationSealReason.MANUAL,
        )
