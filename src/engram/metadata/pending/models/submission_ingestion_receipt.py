from dataclasses import dataclass
from enum import StrEnum

from ._validation import validate_non_empty_string, validate_uuid4


class IngestionReceiptStatus(StrEnum):
    PREPARED = "PREPARED"
    ACCEPTED = "ACCEPTED"


@dataclass(frozen=True, slots=True)
class SubmissionIngestionReceipt:
    """Durable ingestion state for one Object-scoped Version submission."""

    object_id: str
    version_id: str
    fingerprint: bytes
    chunk_ids: tuple[str, ...]
    status: IngestionReceiptStatus
    created_at: int
    accepted_at: int | None = None
    generation_id: str | None = None

    def __post_init__(self) -> None:
        validate_non_empty_string(self.object_id, "object_id")
        validate_uuid4(self.version_id, "version_id")
        if self.generation_id is not None:
            validate_uuid4(self.generation_id, "generation_id")

        if not isinstance(self.fingerprint, bytes):
            raise TypeError("fingerprint must be bytes")
        if len(self.fingerprint) != 32:
            raise ValueError("fingerprint must contain exactly 32 bytes")

        if type(self.chunk_ids) is not tuple:
            raise TypeError("chunk_ids must be a tuple")
        for chunk_id in self.chunk_ids:
            validate_uuid4(chunk_id, "chunk_id")
        if len(self.chunk_ids) != len(set(self.chunk_ids)):
            raise ValueError("chunk_ids must not contain duplicates")

        if not isinstance(self.status, IngestionReceiptStatus):
            raise TypeError("status must be an IngestionReceiptStatus")

        self._validate_timestamp(self.created_at, "created_at")
        if self.accepted_at is not None:
            self._validate_timestamp(self.accepted_at, "accepted_at")
            if self.accepted_at < self.created_at:
                raise ValueError("accepted_at must not precede created_at")

        if self.status is IngestionReceiptStatus.PREPARED:
            if self.accepted_at is not None:
                raise ValueError("PREPARED receipt must not have accepted_at")
        elif self.accepted_at is None:
            raise ValueError("ACCEPTED receipt requires accepted_at")

    @staticmethod
    def _validate_timestamp(value: int, field: str) -> None:
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError(f"{field} must be an integer")
        if value < 0:
            raise ValueError(f"{field} must be non-negative")
