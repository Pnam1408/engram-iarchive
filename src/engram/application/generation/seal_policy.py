"""Pure decision logic for sealing an open Generation Buffer."""

from __future__ import annotations

from .seal_policy_models import (
    GenerationBufferSnapshot,
    GenerationSealDecision,
    GenerationSealPolicyConfig,
    GenerationSealReason,
)


class GenerationSealPolicy:
    """Evaluate soft size, age, and optional record-count thresholds.

    This class has no side effects: it does not seal a Buffer or mutate metadata.
    The caller supplies the current time to keep the policy deterministic.
    """

    def __init__(self, config: GenerationSealPolicyConfig) -> None:
        if not isinstance(config, GenerationSealPolicyConfig):
            raise TypeError("config must be a GenerationSealPolicyConfig")
        self._config = config

    @property
    def config(self) -> GenerationSealPolicyConfig:
        return self._config

    def evaluate(
        self,
        snapshot: GenerationBufferSnapshot,
        *,
        now_ms: int,
    ) -> GenerationSealDecision:
        if not isinstance(snapshot, GenerationBufferSnapshot):
            raise TypeError("snapshot must be a GenerationBufferSnapshot")
        if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
            raise ValueError("now_ms must be a non-negative integer")
        if now_ms < snapshot.created_at:
            raise ValueError("now_ms cannot be earlier than Generation.created_at")

        # Stable priority makes the reported reason deterministic when multiple
        # thresholds are crossed by the same append batch.
        if snapshot.payload_bytes >= self._config.max_payload_bytes:
            return GenerationSealDecision(True, GenerationSealReason.MAX_PAYLOAD_BYTES)
        if (
            self._config.max_record_count is not None
            and snapshot.record_count >= self._config.max_record_count
        ):
            return GenerationSealDecision(True, GenerationSealReason.MAX_RECORD_COUNT)
        if now_ms - snapshot.created_at >= self._config.max_open_duration_ms:
            return GenerationSealDecision(True, GenerationSealReason.MAX_OPEN_DURATION)
        return GenerationSealDecision(False)
