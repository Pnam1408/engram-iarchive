from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class PendingVersionFailureReason(str, Enum):
    INVALID_CIPHERTEXT = "invalid_ciphertext"
    UNRECOVERABLE_STORAGE = "unrecoverable_storage"


@dataclass(frozen=True, slots=True)
class PendingVersionFailureResult:
    object_id: str
    failed_version_id: str
    failed_sequence: int
    reason: PendingVersionFailureReason
    cancelled_version_ids: tuple[str, ...]
    rewound_head_version_id: str | None
    rewound_head_sequence: int

    def __post_init__(self) -> None:
        for name in ("object_id", "failed_version_id"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")
        if isinstance(self.failed_sequence, bool) or not isinstance(self.failed_sequence, int) or self.failed_sequence < 1:
            raise ValueError("failed_sequence must be an integer >= 1")
        if not isinstance(self.reason, PendingVersionFailureReason):
            raise TypeError("reason must be PendingVersionFailureReason")
        if not isinstance(self.cancelled_version_ids, tuple):
            raise TypeError("cancelled_version_ids must be a tuple")
        if any(not isinstance(item, str) or not item.strip() for item in self.cancelled_version_ids):
            raise ValueError("cancelled_version_ids must contain non-empty strings")
        if self.rewound_head_version_id is not None and (
            not isinstance(self.rewound_head_version_id, str)
            or not self.rewound_head_version_id.strip()
        ):
            raise ValueError("rewound_head_version_id must be a non-empty string or None")
        if isinstance(self.rewound_head_sequence, bool) or not isinstance(self.rewound_head_sequence, int) or self.rewound_head_sequence < 0:
            raise ValueError("rewound_head_sequence must be an integer >= 0")
