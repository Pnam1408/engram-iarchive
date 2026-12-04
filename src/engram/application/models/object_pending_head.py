from dataclasses import dataclass
from uuid import UUID


@dataclass(frozen=True, slots=True)
class ObjectPendingHead:
    """Pointer to the highest admitted Pending Version for one Object."""

    object_id: str
    pending_version_id: str
    sequence: int

    def __post_init__(self) -> None:
        if not isinstance(self.object_id, str) or not self.object_id.strip():
            raise ValueError("object_id must be a non-empty string")
        if not isinstance(self.pending_version_id, str):
            raise TypeError("pending_version_id must be a string")
        try:
            UUID(self.pending_version_id)
        except ValueError as exc:
            raise ValueError("pending_version_id must be a valid UUID") from exc
        if isinstance(self.sequence, bool) or not isinstance(self.sequence, int):
            raise TypeError("sequence must be an integer")
        if self.sequence < 1:
            raise ValueError("sequence must be >= 1")
