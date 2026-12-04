from engram.application.models import ObjectPendingHead
from engram.metadata.database import ColumnFamily, KeyCodec
from engram.metadata.database.serialization import deserialize
from engram.metadata.repositories import BaseRepository, CorruptMetadataError


class ObjectPendingHeadConflictError(Exception):
    """The pending head changed since the caller read it."""


class ObjectPendingHeadRepository(BaseRepository):
    """Mutable pointer to the highest admitted Pending Version per Object."""

    _FIELDS = {"object_id", "pending_version_id", "sequence"}

    def get(self, object_id: str) -> ObjectPendingHead | None:
        self._require_non_empty_string(object_id, "object_id")
        key = KeyCodec.object_pending_head_key(object_id)
        raw = self.db.get(ColumnFamily.OBJECT_PENDING_HEADS, key)
        if raw is None:
            return None
        try:
            data = self._require_dict(deserialize(raw), "ObjectPendingHead")
            self._require_fields(data, self._FIELDS, "ObjectPendingHead")
            head = ObjectPendingHead(**data)
            if head.object_id != object_id:
                raise CorruptMetadataError(
                    "ObjectPendingHead object_id does not match storage key"
                )
            return head
        except CorruptMetadataError:
            raise
        except Exception as exc:
            raise CorruptMetadataError(
                f"Cannot decode ObjectPendingHead for {object_id!r}"
            ) from exc

    def stage_update(
        self,
        head: ObjectPendingHead,
        *,
        expected_head: ObjectPendingHead | None,
        batch,
    ) -> None:
        if not isinstance(head, ObjectPendingHead):
            raise TypeError("head must be an ObjectPendingHead")
        if expected_head is not None and not isinstance(
            expected_head, ObjectPendingHead
        ):
            raise TypeError("expected_head must be an ObjectPendingHead or None")
        if head.object_id != (
            expected_head.object_id if expected_head else head.object_id
        ):
            raise ValueError("head and expected_head must refer to the same Object")

        actual = self.get(head.object_id)
        if actual != expected_head:
            raise ObjectPendingHeadConflictError(
                f"Pending head changed for Object {head.object_id!r}"
            )
        if expected_head is not None and head.sequence <= expected_head.sequence:
            raise ValueError("new pending head sequence must be greater than current")
        if batch is None:
            raise TypeError("batch is required")

        self._put_batch(
            batch,
            ColumnFamily.OBJECT_PENDING_HEADS,
            KeyCodec.object_pending_head_key(head.object_id),
            {
                "object_id": head.object_id,
                "pending_version_id": head.pending_version_id,
                "sequence": head.sequence,
            },
        )

    def delete(
        self,
        object_id: str,
        *,
        expected_head: ObjectPendingHead,
        batch,
    ) -> None:
        self._require_non_empty_string(object_id, "object_id")
        if not isinstance(expected_head, ObjectPendingHead):
            raise TypeError("expected_head must be an ObjectPendingHead")
        if expected_head.object_id != object_id:
            raise ValueError("expected_head belongs to another Object")
        if self.get(object_id) != expected_head:
            raise ObjectPendingHeadConflictError(
                f"Pending head changed for Object {object_id!r}"
            )
        if batch is None:
            raise TypeError("batch is required")
        batch.delete(
            ColumnFamily.OBJECT_PENDING_HEADS,
            KeyCodec.object_pending_head_key(object_id),
        )
