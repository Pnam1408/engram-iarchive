import base64
import binascii
from dataclasses import replace

from ...database import ColumnFamily, KeyCodec
from ...database.serialization import deserialize
from ...repositories import (
    BaseRepository,
    RepositoryError,
    CorruptMetadataError,
    RecordAlreadyExistsError,
    InvalidStateTransitionError,
)
from ..models import IngestionReceiptStatus, SubmissionIngestionReceipt
from ..models._validation import validate_uuid4


class SubmissionIngestionReceiptConflictError(RepositoryError):
    """An immutable submission receipt conflicts with an existing receipt."""


class SubmissionIngestionReceiptRepository(BaseRepository):
    """Stores one immutable-content ingestion receipt per Object/Version."""

    _FIELDS = {
        "object_id",
        "version_id",
        "fingerprint",
        "chunk_ids",
        "status",
        "created_at",
        "accepted_at",
        "generation_id",
    }

    @staticmethod
    def _to_dict(receipt: SubmissionIngestionReceipt) -> dict:
        return {
            "object_id": receipt.object_id,
            "version_id": receipt.version_id,
            "fingerprint": base64.b64encode(receipt.fingerprint).decode("ascii"),
            "chunk_ids": list(receipt.chunk_ids),
            "status": receipt.status.value,
            "created_at": receipt.created_at,
            "accepted_at": receipt.accepted_at,
            "generation_id": receipt.generation_id,
        }

    @classmethod
    def _from_dict(cls, data: dict) -> SubmissionIngestionReceipt:
        legacy_fields = cls._FIELDS - {"generation_id"}
        if not isinstance(data, dict) or not legacy_fields.issubset(data) or set(data) - cls._FIELDS:
            raise CorruptMetadataError("SubmissionIngestionReceipt has invalid fields")
        fingerprint = data["fingerprint"]
        if not isinstance(fingerprint, str):
            raise ValueError("fingerprint must be a Base64 string")
        try:
            fingerprint_bytes = base64.b64decode(fingerprint, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("Invalid Base64 fingerprint") from exc

        chunk_ids = data["chunk_ids"]
        if not isinstance(chunk_ids, list):
            raise ValueError("chunk_ids must be a list")

        return SubmissionIngestionReceipt(
            object_id=data["object_id"],
            version_id=data["version_id"],
            fingerprint=fingerprint_bytes,
            chunk_ids=tuple(chunk_ids),
            status=IngestionReceiptStatus(data["status"]),
            created_at=data["created_at"],
            accepted_at=data["accepted_at"],
            generation_id=data.get("generation_id"),
        )

    def get(
        self,
        object_id: str,
        version_id: str,
    ) -> SubmissionIngestionReceipt | None:
        self._require_non_empty_string(object_id, "object_id")
        validate_uuid4(version_id, "version_id")

        key = KeyCodec.submission_ingestion_receipt_key(object_id, version_id)
        raw = self.db.get(ColumnFamily.SUBMISSION_INGESTION_RECEIPTS, key)
        if raw is None:
            return None

        try:
            data = self._require_dict(
                deserialize(raw), "SubmissionIngestionReceipt"
            )
            receipt = self._from_dict(data)
            if receipt.object_id != object_id or receipt.version_id != version_id:
                raise CorruptMetadataError(
                    "SubmissionIngestionReceipt fields do not match storage key"
                )
            return receipt
        except CorruptMetadataError:
            raise
        except Exception as exc:
            raise CorruptMetadataError(
                "Cannot decode stored SubmissionIngestionReceipt"
            ) from exc

    def put(self, receipt: SubmissionIngestionReceipt, batch) -> None:
        if not isinstance(receipt, SubmissionIngestionReceipt):
            raise TypeError("receipt must be a SubmissionIngestionReceipt")
        if batch is None:
            raise TypeError("batch is required")

        existing = self.get(receipt.object_id, receipt.version_id)
        if existing is not None:
            if existing == receipt:
                raise RecordAlreadyExistsError(
                    "SubmissionIngestionReceipt already exists"
                )
            raise SubmissionIngestionReceiptConflictError(
                "SubmissionIngestionReceipt content conflicts with existing receipt"
            )

        self._put_batch(
            batch,
            ColumnFamily.SUBMISSION_INGESTION_RECEIPTS,
            KeyCodec.submission_ingestion_receipt_key(
                receipt.object_id, receipt.version_id
            ),
            self._to_dict(receipt),
        )

    def update_status(
        self,
        object_id: str,
        version_id: str,
        *,
        status: IngestionReceiptStatus,
        accepted_at: int | None = None,
        batch,
    ) -> SubmissionIngestionReceipt:
        """Stage PREPARED -> ACCEPTED without changing submission identity."""
        if not isinstance(status, IngestionReceiptStatus):
            raise TypeError("status must be an IngestionReceiptStatus")
        if batch is None:
            raise TypeError("batch is required")

        current = self.get(object_id, version_id)
        if current is None:
            raise KeyError(
                f"SubmissionIngestionReceipt {object_id!r}/{version_id!r} not found"
            )

        if status is current.status:
            if status is IngestionReceiptStatus.ACCEPTED and accepted_at == current.accepted_at:
                return current
            if status is IngestionReceiptStatus.PREPARED and accepted_at is None:
                return current

        if current.status is not IngestionReceiptStatus.PREPARED or status is not IngestionReceiptStatus.ACCEPTED:
            raise InvalidStateTransitionError(
                f"Invalid ingestion receipt transition: "
                f"{current.status.value!r} -> {status.value!r}"
            )

        updated = replace(
            current,
            status=IngestionReceiptStatus.ACCEPTED,
            accepted_at=accepted_at,
        )
        key = KeyCodec.submission_ingestion_receipt_key(object_id, version_id)
        self._put_batch(
            batch,
            ColumnFamily.SUBMISSION_INGESTION_RECEIPTS,
            key,
            self._to_dict(updated),
        )
        return updated
