from ...database import ColumnFamily, KeyCodec
from ...database.serialization import deserialize
from ..models import PendingChunkSource
from ..models._validation import validate_uuid4

from ...repositories import (
    BaseRepository,
    CorruptMetadataError,
    RecordAlreadyExistsError,
)


class PendingChunkSourceRepository(BaseRepository):
    """Indexes encrypted chunks staged by pending submissions."""

    _FIELDS = {
        "object_id",
        "chunk_id",
        "source_version_id",
    }

    @staticmethod
    def _to_dict(source: PendingChunkSource) -> dict:
        return {
            "object_id": source.object_id,
            "chunk_id": source.chunk_id,
            "source_version_id": source.source_version_id,
        }

    @classmethod
    def _from_dict(cls, data: dict) -> PendingChunkSource:
        cls._require_fields(data, cls._FIELDS, "PendingChunkSource")
        return PendingChunkSource(**data)

    def _decode_primary(
        self,
        raw: bytes,
        object_id: str,
        chunk_id: str,
        source_version_id: str,
    ) -> PendingChunkSource:
        try:
            data = self._require_dict(
                deserialize(raw),
                "PendingChunkSource",
            )
            source = self._from_dict(data)

            if (
                source.object_id != object_id
                or source.chunk_id != chunk_id
                or source.source_version_id != source_version_id
            ):
                raise CorruptMetadataError(
                    "PendingChunkSource fields do not match storage key"
                )

            return source

        except CorruptMetadataError:
            raise
        except Exception as exc:
            raise CorruptMetadataError(
                "Cannot decode stored PendingChunkSource"
            ) from exc

    @staticmethod
    def _decode_index_key(
        key: bytes,
        prefix: bytes,
    ) -> str:
        try:
            if not key.startswith(prefix):
                raise CorruptMetadataError("PendingChunkSource index prefix mismatch")

            value, end = KeyCodec.decode_string(key, len(prefix))

            if end != len(key):
                raise CorruptMetadataError("Invalid PendingChunkSource index key")

            return value

        except CorruptMetadataError:
            raise
        except Exception as exc:
            raise CorruptMetadataError(
                "Cannot decode PendingChunkSource index key"
            ) from exc

    def _validate_index(
        self,
        object_id: str,
        chunk_id: str,
        source_version_id: str,
        expected_index_key: bytes,
    ) -> None:
        raw_index = self.db.get(
            ColumnFamily.PENDING_CHUNK_SOURCE_INDEX,
            expected_index_key,
        )

        if raw_index is None:
            raise CorruptMetadataError(
                "PendingChunkSource primary record has no secondary index"
            )

        try:
            index_data = self._require_dict(
                deserialize(raw_index),
                "PendingChunkSource index",
            )
            self._require_fields(
                index_data,
                {"object_id", "chunk_id", "source_version_id"},
                "PendingChunkSource index",
            )

            if index_data != {
                "object_id": object_id,
                "chunk_id": chunk_id,
                "source_version_id": source_version_id,
            }:
                raise CorruptMetadataError(
                    "PendingChunkSource secondary index does not match key"
                )

        except CorruptMetadataError:
            raise
        except Exception as exc:
            raise CorruptMetadataError(
                "Cannot decode PendingChunkSource secondary index"
            ) from exc

    def list_sources(
        self,
        object_id: str,
        chunk_id: str,
    ) -> tuple[PendingChunkSource, ...]:
        self._require_non_empty_string(object_id, "object_id")
        validate_uuid4(chunk_id, "chunk_id")
        source_prefix = KeyCodec.pending_chunk_source_prefix(
            object_id,
            chunk_id,
        )

        result = []

        for key, raw in self.db.iter_prefix(
            ColumnFamily.PENDING_CHUNK_SOURCES,
            source_prefix,
        ):
            source_version_id = self._decode_index_key(
                key,
                source_prefix,
            )

            source = self._decode_primary(
                raw,
                object_id,
                chunk_id,
                source_version_id,
            )

            index_key = KeyCodec.pending_chunk_source_index_key(
                object_id,
                source_version_id,
                chunk_id,
            )

            self._validate_index(
                object_id,
                chunk_id,
                source_version_id,
                index_key,
            )

            result.append(source)

        result.sort(key=lambda item: item.source_version_id)
        return tuple(result)

    def list_by_source(
        self,
        object_id: str,
        source_version_id: str,
    ) -> tuple[PendingChunkSource, ...]:
        self._require_non_empty_string(object_id, "object_id")
        validate_uuid4(source_version_id, "source_version_id")
        self._require_non_empty_string(
            source_version_id,
            "source_version_id",
        )

        prefix = KeyCodec.pending_chunk_source_index_prefix(
            object_id,
            source_version_id,
        )

        result = []

        for index_key, raw_index in self.db.iter_prefix(
            ColumnFamily.PENDING_CHUNK_SOURCE_INDEX,
            prefix,
        ):
            chunk_id = self._decode_index_key(index_key, prefix)

            try:
                index_data = self._require_dict(
                    deserialize(raw_index),
                    "PendingChunkSource index",
                )
                self._require_fields(
                    index_data,
                    {"object_id", "chunk_id", "source_version_id"},
                    "PendingChunkSource index",
                )

                if index_data != {
                    "object_id": object_id,
                    "chunk_id": chunk_id,
                    "source_version_id": source_version_id,
                }:
                    raise CorruptMetadataError(
                        "PendingChunkSource index fields do not match key"
                    )

            except CorruptMetadataError:
                raise
            except Exception as exc:
                raise CorruptMetadataError(
                    "Cannot decode PendingChunkSource secondary index"
                ) from exc

            primary_key = KeyCodec.pending_chunk_source_key(
                object_id,
                chunk_id,
                source_version_id,
            )

            raw_primary = self.db.get(
                ColumnFamily.PENDING_CHUNK_SOURCES,
                primary_key,
            )

            if raw_primary is None:
                raise CorruptMetadataError(
                    "PendingChunkSource index references missing primary record"
                )

            source = self._decode_primary(
                raw_primary,
                object_id,
                chunk_id,
                source_version_id,
            )

            result.append(source)

        result.sort(key=lambda item: item.chunk_id)
        return tuple(result)

    def put(
        self,
        source: PendingChunkSource,
        batch,
    ) -> None:
        if not isinstance(source, PendingChunkSource):
            raise TypeError("source must be a PendingChunkSource")
        if batch is None:
            raise TypeError("batch is required")

        primary_key = KeyCodec.pending_chunk_source_key(
            source.object_id,
            source.chunk_id,
            source.source_version_id,
        )

        index_key = KeyCodec.pending_chunk_source_index_key(
            source.object_id,
            source.source_version_id,
            source.chunk_id,
        )

        raw_primary = self.db.get(
            ColumnFamily.PENDING_CHUNK_SOURCES,
            primary_key,
        )
        raw_index = self.db.get(
            ColumnFamily.PENDING_CHUNK_SOURCE_INDEX,
            index_key,
        )

        if raw_primary is not None and raw_index is not None:
            existing = self._decode_primary(
                raw_primary,
                source.object_id,
                source.chunk_id,
                source.source_version_id,
            )
            self._validate_index(
                source.object_id,
                source.chunk_id,
                source.source_version_id,
                index_key,
            )

            if existing == source:
                return

            raise CorruptMetadataError(
                "Existing PendingChunkSource conflicts with new record"
            )

        if raw_primary is not None or raw_index is not None:
            raise CorruptMetadataError(
                "PendingChunkSource primary record and index are inconsistent"
            )

        self._put_batch(
            batch,
            ColumnFamily.PENDING_CHUNK_SOURCES,
            primary_key,
            self._to_dict(source),
        )

        self._put_batch(
            batch,
            ColumnFamily.PENDING_CHUNK_SOURCE_INDEX,
            index_key,
            self._to_dict(source),
        )

    def delete(
        self,
        object_id: str,
        chunk_id: str,
        source_version_id: str,
        batch,
    ) -> None:
        self._require_non_empty_string(object_id, "object_id")
        validate_uuid4(chunk_id, "chunk_id")
        validate_uuid4(source_version_id, "source_version_id")
        if batch is None:
            raise TypeError("batch is required")

        primary_key = KeyCodec.pending_chunk_source_key(
            object_id,
            chunk_id,
            source_version_id,
        )

        index_key = KeyCodec.pending_chunk_source_index_key(
            object_id,
            source_version_id,
            chunk_id,
        )

        raw_primary = self.db.get(
            ColumnFamily.PENDING_CHUNK_SOURCES,
            primary_key,
        )
        raw_index = self.db.get(
            ColumnFamily.PENDING_CHUNK_SOURCE_INDEX,
            index_key,
        )

        if raw_primary is None and raw_index is None:
            return

        if raw_primary is None or raw_index is None:
            raise CorruptMetadataError(
                "PendingChunkSource primary record and index are inconsistent"
            )

        self._decode_primary(
            raw_primary,
            object_id,
            chunk_id,
            source_version_id,
        )

        self._validate_index(
            object_id,
            chunk_id,
            source_version_id,
            index_key,
        )

        batch.delete(
            ColumnFamily.PENDING_CHUNK_SOURCES,
            primary_key,
        )
        batch.delete(
            ColumnFamily.PENDING_CHUNK_SOURCE_INDEX,
            index_key,
        )

    def delete_by_source(
        self,
        object_id: str,
        source_version_id: str,
        batch,
    ) -> None:
        self._require_non_empty_string(object_id, "object_id")
        validate_uuid4(source_version_id, "source_version_id")
        if batch is None:
            raise TypeError("batch is required")

        sources = self.list_by_source(object_id, source_version_id)

        for source in sources:
            self.delete(
                source.object_id,
                source.chunk_id,
                source.source_version_id,
                batch,
            )
