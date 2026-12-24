"""Results returned by Generation lifecycle decisions."""

from __future__ import annotations

from dataclasses import dataclass

from engram.application.generation.seal_policy_models import GenerationSealReason


@dataclass(frozen=True, slots=True)
class GenerationLifecycleResult:
    generation_id: str | None
    sealed: bool
    reason: GenerationSealReason | None = None

    def __post_init__(self) -> None:
        if self.generation_id is not None and (
            not isinstance(self.generation_id, str) or not self.generation_id.strip()
        ):
            raise ValueError("generation_id must be a non-empty string or None")
        if not isinstance(self.sealed, bool):
            raise TypeError("sealed must be bool")
        if self.sealed and self.generation_id is None:
            raise ValueError("a sealed result must identify its Generation")
        if self.reason is not None and not self.sealed:
            raise ValueError("reason cannot be set when sealed is False")
