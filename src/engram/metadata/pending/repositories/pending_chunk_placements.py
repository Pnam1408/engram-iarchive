from ...database import ColumnFamily, KeyCodec
from ...database.serialization import deserialize
from ...repositories import (
    BaseRepository,
    RepositoryError,
    CorruptMetadataError,
    RecordAlreadyExistsError,
)
from ..models import PendingChunkPlacement
from ..models._validation import validate_uuid4


class PendingChunkPlacementConflictError(RepositoryError):
    """An Object-scoped Chunk already has a different ingestion placement."""


class PendingChunkPlacementRepository(BaseRepository):
    """Stores one immutable ingestion placement per Object-scoped Chunk."""

    _FIELDS = {
        "object_id",
        "chunk_id",
        "generation_id",
        "record_id",
        "record_hash",
        "record_length",
        "source_version_id",
        "created_at",
    }

    @staticmethod
    def _to_dict(placement: PendingChunkPlacement) -> dict:
        from ...database.serialization import encode_bytes

        return {
            "object_id": placement.object_id,
            "chunk_id": placement.chunk_id,
            "generation_id": placement.generation_id,
            "record_id": placement.record_id,
            "record_hash": encode_bytes(placement.record_hash),
            "record_length": placement.record_length,
            "source_version_id": placement.source_version_id,
            "created_at": placement.created_at,
        }

    @classmethod
    def _from_dict(cls, data: dict) -> PendingChunkPlacement:
        from ...database.serialization import decode_bytes

        cls._require_fields(data, cls._FIELDS, "PendingChunkPlacement")
        return PendingChunkPlacement(
            object_id=data["object_id"],
            chunk_id=data["chunk_id"],
            generation_id=data["generation_id"],
            record_id=data["record_id"],
            record_hash=decode_bytes(data["record_hash"], "record_hash"),
            record_length=data["record_length"],
            source_version_id=data["source_version_id"],
            created_at=data["created_at"],
        )

    def get(
        self,
        object_id: str,
        chunk_id: str,
    ) -> PendingChunkPlacement | None:
        self._require_non_empty_string(object_id, "object_id")
        validate_uuid4(chunk_id, "chunk_id")

        key = KeyCodec.pending_chunk_placement_key(object_id, chunk_id)
        raw = self.db.get(ColumnFamily.PENDING_CHUNK_PLACEMENTS, key)
        if raw is None:
            return None
        try:
            data = self._require_dict(deserialize(raw), "PendingChunkPlacement")
            placement = self._from_dict(data)
            if placement.object_id != object_id or placement.chunk_id != chunk_id:
                raise CorruptMetadataError(
                    "PendingChunkPlacement fields do not match storage key"
                )
            return placement
        except CorruptMetadataError:
            raise
        except Exception as exc:
            raise CorruptMetadataError(
                "Cannot decode stored PendingChunkPlacement"
            ) from exc

    def put(self, placement: PendingChunkPlacement, batch) -> None:
        if not isinstance(placement, PendingChunkPlacement):
            raise TypeError("placement must be a PendingChunkPlacement")
        if batch is None:
            raise TypeError("batch is required")

        existing = self.get(placement.object_id, placement.chunk_id)
        if existing is not None:
            if existing == placement:
                raise RecordAlreadyExistsError(
                    "PendingChunkPlacement already exists"
                )
            raise PendingChunkPlacementConflictError(
                "Object-scoped Chunk already has a different PendingChunkPlacement"
            )

        self._put_batch(
            batch,
            ColumnFamily.PENDING_CHUNK_PLACEMENTS,
            KeyCodec.pending_chunk_placement_key(
                placement.object_id, placement.chunk_id
            ),
            self._to_dict(placement),
        )
