from dataclasses import dataclass
from enum import Enum


class UpdateStrategyType(str, Enum):
    APPEND = "append"
    SPARSE_UPDATE = "sparse_update"


@dataclass(frozen=True, slots=True)
class UpdateRequest:
    """Caller request for an Object update; data interpretation belongs to strategy."""

    object_id: str
    data: bytes
    strategy: UpdateStrategyType
    expected_head_sequence: int

    def __post_init__(self) -> None:
        if not isinstance(self.object_id, str):
            raise TypeError("object_id must be a string")
        if not self.object_id:
            raise ValueError("object_id must not be empty")
        if not isinstance(self.data, bytes):
            raise TypeError("data must be bytes")
        if not isinstance(self.strategy, UpdateStrategyType):
            raise TypeError("strategy must be an UpdateStrategyType")
        if (isinstance(self.expected_head_sequence, bool)
                or not isinstance(self.expected_head_sequence, int)):
            raise TypeError("expected_head_sequence must be an integer")
        if self.expected_head_sequence < 0:
            raise ValueError("expected_head_sequence must be non-negative")
