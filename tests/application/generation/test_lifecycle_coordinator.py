from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from engram.application.generation.coordinator import CoordinatorState
from engram.application.generation.lifecycle import GenerationLifecycleCoordinator
from engram.application.generation.seal_policy import GenerationSealPolicy
from engram.application.generation.seal_policy_models import (
    GenerationSealPolicyConfig,
    GenerationSealReason,
)


@dataclass
class FakeBufferSnapshot:
    generation_id: str
    entry_count: int
    payload_size: int
    state: str = "OPEN"


class FakeGenerationCoordinator:
    def __init__(
        self,
        *,
        active: tuple[object, FakeBufferSnapshot] | None = None,
        state: CoordinatorState = CoordinatorState.ACTIVE,
        seal_pending_id: str | None = None,
    ) -> None:
        self.state = state
        self.seal_pending_generation_id = seal_pending_id
        self.active = active
        self.sealed: list[str] = []

    def get_active_buffer_snapshot(self):
        return self.active

    def seal_buffer(self, generation_id: str):
        self.sealed.append(generation_id)


def make_active(
    *,
    created_at: int = 1_000,
    entry_count: int = 1,
    payload_size: int = 100,
):
    generation = SimpleNamespace(
        generation_id="generation-1",
        created_at=created_at,
    )
    buffer = FakeBufferSnapshot(
        generation_id="generation-1",
        entry_count=entry_count,
        payload_size=payload_size,
    )
    return generation, buffer


def make_lifecycle(
    coordinator: FakeGenerationCoordinator,
    *,
    now_ms: int = 2_000,
) -> GenerationLifecycleCoordinator:
    policy = GenerationSealPolicy(
        GenerationSealPolicyConfig(
            max_payload_bytes=1_000,
            max_open_duration_ms=60_000,
            max_record_count=10,
        )
    )
    return GenerationLifecycleCoordinator(
        generation_coordinator=coordinator,
        seal_policy=policy,
        clock=lambda: now_ms,
    )


def test_evaluate_returns_unsealed_when_there_is_no_active_generation() -> None:
    coordinator = FakeGenerationCoordinator(active=None)
    result = make_lifecycle(coordinator).evaluate_active_generation()

    assert result.generation_id is None
    assert result.sealed is False
    assert coordinator.sealed == []


def test_evaluate_does_not_seal_empty_generation() -> None:
    coordinator = FakeGenerationCoordinator(active=make_active(entry_count=0))
    result = make_lifecycle(coordinator).evaluate_active_generation()

    assert result.generation_id == "generation-1"
    assert result.sealed is False
    assert result.reason is None
    assert coordinator.sealed == []


def test_evaluate_keeps_generation_open_below_thresholds() -> None:
    coordinator = FakeGenerationCoordinator(active=make_active())
    result = make_lifecycle(coordinator).evaluate_active_generation()

    assert result.generation_id == "generation-1"
    assert result.sealed is False
    assert coordinator.sealed == []


@pytest.mark.parametrize(
    ("payload_size", "entry_count", "now_ms", "expected_reason"),
    [
        (1_000, 1, 2_000, GenerationSealReason.MAX_PAYLOAD_BYTES),
        (999, 10, 2_000, GenerationSealReason.MAX_RECORD_COUNT),
        (100, 1, 61_000, GenerationSealReason.MAX_OPEN_DURATION),
    ],
)
def test_evaluate_seals_when_a_threshold_is_reached(
    payload_size: int,
    entry_count: int,
    now_ms: int,
    expected_reason: GenerationSealReason,
) -> None:
    coordinator = FakeGenerationCoordinator(
        active=make_active(payload_size=payload_size, entry_count=entry_count)
    )

    result = make_lifecycle(coordinator, now_ms=now_ms).evaluate_active_generation()

    assert result.generation_id == "generation-1"
    assert result.sealed is True
    assert result.reason is expected_reason
    assert coordinator.sealed == ["generation-1"]


def test_manual_flush_seals_non_empty_generation_below_thresholds() -> None:
    coordinator = FakeGenerationCoordinator(active=make_active())
    result = make_lifecycle(coordinator).seal_active_generation()

    assert result.generation_id == "generation-1"
    assert result.sealed is True
    assert result.reason is GenerationSealReason.MANUAL
    assert coordinator.sealed == ["generation-1"]


def test_manual_flush_does_not_seal_empty_generation() -> None:
    coordinator = FakeGenerationCoordinator(active=make_active(entry_count=0))
    result = make_lifecycle(coordinator).seal_active_generation()

    assert result.sealed is False
    assert result.reason is None
    assert coordinator.sealed == []


def test_seal_pending_generation_is_returned_without_sealing_again() -> None:
    coordinator = FakeGenerationCoordinator(
        state=CoordinatorState.SEAL_PENDING,
        seal_pending_id="generation-pending",
    )

    result = make_lifecycle(coordinator).evaluate_active_generation()

    assert result.generation_id == "generation-pending"
    assert result.sealed is True
    assert result.reason is None
    assert coordinator.sealed == []


def test_manual_flush_returns_existing_seal_pending_generation() -> None:
    coordinator = FakeGenerationCoordinator(
        state=CoordinatorState.SEAL_PENDING,
        seal_pending_id="generation-pending",
    )

    result = make_lifecycle(coordinator).seal_active_generation()

    assert result.generation_id == "generation-pending"
    assert result.sealed is True
    assert result.reason is None
    assert coordinator.sealed == []
