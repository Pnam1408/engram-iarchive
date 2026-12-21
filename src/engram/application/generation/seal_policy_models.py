"""Value objects for Generation automatic-seal policy."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class GenerationSealReason(StrEnum):
    MAX_PAYLOAD_BYTES = "max_payload_bytes"
    MAX_OPEN_DURATION = "max_open_duration"
    MAX_RECORD_COUNT = "max_record_count"
    MANUAL = "manual"


@dataclass(frozen=True, slots=True)
class GenerationSealPolicyConfig:
    """Soft thresholds evaluated after a complete append batch."""

    max_payload_bytes: int
    max_open_duration_ms: int
    max_record_count: int | None = None

    def __post_init__(self) -> None:
        for name in ("max_payload_bytes", "max_open_duration_ms"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        if self.max_record_count is not None and (
            isinstance(self.max_record_count, bool)
            or not isinstance(self.max_record_count, int)
            or self.max_record_count <= 0
        ):
            raise ValueError("max_record_count must be a positive integer or None")


@dataclass(frozen=True, slots=True)
class GenerationBufferSnapshot:
    generation_id: str
    created_at: int
    payload_bytes: int
    record_count: int

    def __post_init__(self) -> None:
        if not isinstance(self.generation_id, str) or not self.generation_id.strip():
            raise ValueError("generation_id must be a non-empty string")
        for name in ("created_at", "payload_bytes", "record_count"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")


@dataclass(frozen=True, slots=True)
class GenerationSealDecision:
    should_seal: bool
    reason: GenerationSealReason | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.should_seal, bool):
            raise TypeError("should_seal must be bool")
        if self.should_seal != (self.reason is not None):
            raise ValueError("reason must be set exactly when should_seal is True")
