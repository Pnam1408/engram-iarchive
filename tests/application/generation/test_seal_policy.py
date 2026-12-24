from __future__ import annotations

import pytest

from engram.application.generation.seal_policy import GenerationSealPolicy
from engram.application.generation.seal_policy_models import (
    GenerationBufferSnapshot,
    GenerationSealPolicyConfig,
    GenerationSealReason,
)


@pytest.fixture
def policy() -> GenerationSealPolicy:
    return GenerationSealPolicy(
        GenerationSealPolicyConfig(
            max_payload_bytes=1_000,
            max_open_duration_ms=60_000,
            max_record_count=10,
        )
    )


def snapshot(
    *,
    created_at: int = 1_000,
    payload_bytes: int = 100,
    record_count: int = 1,
) -> GenerationBufferSnapshot:
    return GenerationBufferSnapshot(
        generation_id="generation-1",
        created_at=created_at,
        payload_bytes=payload_bytes,
        record_count=record_count,
    )


def test_policy_does_not_seal_below_all_thresholds(policy: GenerationSealPolicy) -> None:
    decision = policy.evaluate(snapshot(), now_ms=2_000)

    assert decision.should_seal is False
    assert decision.reason is None


def test_policy_seals_at_payload_threshold(policy: GenerationSealPolicy) -> None:
    decision = policy.evaluate(
        snapshot(payload_bytes=1_000, record_count=2),
        now_ms=2_000,
    )

    assert decision.should_seal is True
    assert decision.reason is GenerationSealReason.MAX_PAYLOAD_BYTES


def test_policy_seals_at_record_count_threshold(policy: GenerationSealPolicy) -> None:
    decision = policy.evaluate(
        snapshot(payload_bytes=999, record_count=10),
        now_ms=2_000,
    )

    assert decision.should_seal is True
    assert decision.reason is GenerationSealReason.MAX_RECORD_COUNT


def test_policy_seals_at_open_duration_threshold(policy: GenerationSealPolicy) -> None:
    decision = policy.evaluate(snapshot(created_at=1_000), now_ms=61_000)

    assert decision.should_seal is True
    assert decision.reason is GenerationSealReason.MAX_OPEN_DURATION


def test_payload_threshold_has_deterministic_priority(policy: GenerationSealPolicy) -> None:
    decision = policy.evaluate(
        snapshot(payload_bytes=1_000, record_count=10, created_at=1_000),
        now_ms=61_000,
    )

    assert decision.reason is GenerationSealReason.MAX_PAYLOAD_BYTES


@pytest.mark.parametrize(
    "now_ms",
    [-1, True, 1.5],
)
def test_policy_rejects_invalid_now_ms(
    policy: GenerationSealPolicy,
    now_ms: int,
) -> None:
    with pytest.raises(ValueError):
        policy.evaluate(snapshot(), now_ms=now_ms)


def test_policy_rejects_time_before_generation_creation(
    policy: GenerationSealPolicy,
) -> None:
    with pytest.raises(ValueError, match="earlier"):
        policy.evaluate(snapshot(created_at=2_000), now_ms=1_999)
