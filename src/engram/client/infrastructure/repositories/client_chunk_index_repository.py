from __future__ import annotations

from threading import RLock

from engram.client.infrastructure.coordination import (
    ClientPersistenceLockManager,
    shared_client_persistence_lock_manager,
)
from engram.client.models import ClientChunkIndexEntry, ClientChunkStatus
from engram.metadata.database import (
    ColumnFamily,
    KeyCodec,
    MetadataDB,
    decode_bytes,
    deserialize,
    encode_bytes,
    serialize,
)
from engram.metadata.repositories import CorruptMetadataError


_LOCK_MANAGER_INIT = RLock()


class ClientChunkIndexRepositoryError(Exception):
    """Base error for Client Chunk Index persistence failures."""


class ClientChunkIdentityConflict(ClientChunkIndexRepositoryError):
    """An existing Object-scoped ChunkID or dedup identity conflicts."""


class RocksDBClientChunkIndexRepository:
    """RocksDB implementation of the Client-local Object-scoped Chunk index.

    The supplied MetadataDB must be the Client's independent database. No
    Application database or Application repository is accepted or accessed.
    Primary records and both secondary indexes are updated in one MetadataBatch.
    """

    _SCHEMA_VERSION = 1
    _FIELDS = {
        "schema_version",
        "object_id",
        "chunk_id",
        "content_hash",
        "plaintext_size",
        "origin_version_id",
        "status",
        "created_at",
        "accepted_at",
        "committed_at",
    }

    def __init__(
        self,
        db: MetadataDB,
        lock_manager: ClientPersistenceLockManager | None = None,
    ) -> None:
        if not isinstance(db, MetadataDB):
            raise TypeError("db must be a MetadataDB")
        self.db = db
        if lock_manager is not None:
            self.lock_manager = lock_manager
        else:
            # Must use the same DB-attached lock as ClientStateRepository.
            self.lock_manager = shared_client_persistence_lock_manager(db)

    @staticmethod
    def _primary_key(object_id: str, chunk_id: str) -> bytes:
        return KeyCodec.chunk_key(object_id, chunk_id)

    @staticmethod
    def _dedup_key(entry: ClientChunkIndexEntry) -> bytes:
        return KeyCodec.chunk_dedup_key(
            entry.object_id, entry.content_hash, entry.plaintext_size
        )

    @staticmethod
    def _version_prefix(object_id: str, version_id: str) -> bytes:
        return KeyCodec.client_chunk_version_prefix(object_id, version_id)

    @staticmethod
    def _version_key(entry: ClientChunkIndexEntry) -> bytes:
        return KeyCodec.client_chunk_version_key(
            entry.object_id, entry.origin_version_id, entry.chunk_id
        )

    @classmethod
    def _to_dict(cls, entry: ClientChunkIndexEntry) -> dict:
        if not isinstance(entry, ClientChunkIndexEntry):
            raise TypeError("entry must be a ClientChunkIndexEntry")
        return {
            "schema_version": cls._SCHEMA_VERSION,
            "object_id": entry.object_id,
            "chunk_id": entry.chunk_id,
            "content_hash": encode_bytes(entry.content_hash),
            "plaintext_size": entry.plaintext_size,
            "origin_version_id": entry.origin_version_id,
            "status": entry.status.value,
            "created_at": entry.created_at,
            "accepted_at": entry.accepted_at,
            "committed_at": entry.committed_at,
        }

    @classmethod
    def _from_dict(cls, data: dict) -> ClientChunkIndexEntry:
        if not isinstance(data, dict) or data.keys() != cls._FIELDS:
            raise ValueError("Invalid ClientChunkIndexEntry fields")
        version = data["schema_version"]
        if isinstance(version, bool) or not isinstance(version, int) or version != cls._SCHEMA_VERSION:
            raise ValueError(f"Unsupported ClientChunkIndexEntry schema version: {version!r}")
        return ClientChunkIndexEntry(
            object_id=data["object_id"],
            chunk_id=data["chunk_id"],
            content_hash=decode_bytes(data["content_hash"], "content_hash"),
            plaintext_size=data["plaintext_size"],
            origin_version_id=data["origin_version_id"],
            status=ClientChunkStatus(data["status"]),
            created_at=data["created_at"],
            accepted_at=data["accepted_at"],
            committed_at=data["committed_at"],
        )

    def _read_primary_unlocked(
        self, object_id: str, chunk_id: str
    ) -> ClientChunkIndexEntry | None:
        raw = self.db.get(
            ColumnFamily.CLIENT_CHUNK_INDEX,
            self._primary_key(object_id, chunk_id),
        )
        if raw is None:
            return None
        try:
            entry = self._from_dict(deserialize(raw))
            if entry.object_id != object_id or entry.chunk_id != chunk_id:
                raise ValueError("Client Chunk entry identity does not match key")
            return entry
        except Exception as exc:
            if isinstance(exc, CorruptMetadataError):
                raise
            raise CorruptMetadataError(
                f"Cannot decode Client Chunk index entry {object_id!r}/{chunk_id!r}"
            ) from exc

    def get(
        self,
        object_id: str,
        content_hash: bytes,
        plaintext_size: int,
    ) -> ClientChunkIndexEntry | None:
        if not isinstance(object_id, str) or not object_id:
            raise ValueError("object_id must be a non-empty string")
        dedup_key = (
            KeyCodec.encode_string(object_id)
            + KeyCodec.encode_hash(content_hash)
            + KeyCodec.encode_uint64(plaintext_size)
        )
        with self.lock_manager.lock_for(object_id):
            raw = self.db.get(ColumnFamily.CLIENT_CHUNK_DEDUP_INDEX, dedup_key)
            if raw is None:
                return None
            try:
                chunk_id, end = KeyCodec.decode_string(raw)
                if end != len(raw):
                    raise ValueError("Trailing bytes in Client Chunk dedup value")
            except Exception as exc:
                raise CorruptMetadataError(
                    f"Cannot decode Client Chunk dedup index for Object {object_id!r}"
                ) from exc

            entry = self._read_primary_unlocked(object_id, chunk_id)
            if entry is None:
                raise CorruptMetadataError(
                    "Client Chunk dedup index references a missing primary record"
                )
            if (
                entry.content_hash != content_hash
                or entry.plaintext_size != plaintext_size
            ):
                raise CorruptMetadataError("Client Chunk dedup index identity mismatch")
            if entry.status is ClientChunkStatus.INVALID:
                return None
            return entry

    def get_by_chunk_id(
        self, object_id: str, chunk_id: str
    ) -> ClientChunkIndexEntry | None:
        self._primary_key(object_id, chunk_id)
        with self.lock_manager.lock_for(object_id):
            return self._read_primary_unlocked(object_id, chunk_id)

    @staticmethod
    def _assert_same_identity(
        existing: ClientChunkIndexEntry, incoming: ClientChunkIndexEntry
    ) -> None:
        fields = (
            "object_id",
            "chunk_id",
            "content_hash",
            "plaintext_size",
            "origin_version_id",
            "created_at",
        )
        if any(getattr(existing, field) != getattr(incoming, field) for field in fields):
            raise ClientChunkIdentityConflict(
                "Existing Client Chunk has conflicting immutable identity metadata"
            )

    def register_accepted(
        self, entry: ClientChunkIndexEntry
    ) -> ClientChunkIndexEntry:
        if not isinstance(entry, ClientChunkIndexEntry):
            raise TypeError("entry must be a ClientChunkIndexEntry")
        if entry.status is not ClientChunkStatus.PENDING:
            raise ValueError("register_accepted requires a PENDING entry")

        object_id = entry.object_id
        primary_key = self._primary_key(object_id, entry.chunk_id)
        dedup_key = self._dedup_key(entry)
        version_key = self._version_key(entry)

        with self.lock_manager.lock_for(object_id):
            existing = self._read_primary_unlocked(object_id, entry.chunk_id)
            if existing is not None:
                self._assert_same_identity(existing, entry)
                # INVALID is terminal. In particular, do not recreate its
                # dedup mapping when a stale accepted submission is replayed.
                if existing.status is ClientChunkStatus.INVALID:
                    return existing
                mapped_raw = self.db.get(
                    ColumnFamily.CLIENT_CHUNK_DEDUP_INDEX, dedup_key
                )
                if mapped_raw != KeyCodec.encode_string(existing.chunk_id):
                    raise CorruptMetadataError(
                        "Existing Client Chunk is missing its dedup index mapping"
                    )
                if self.db.get(
                    ColumnFamily.CLIENT_CHUNK_VERSION_INDEX, version_key
                ) is None:
                    raise CorruptMetadataError(
                        "Existing Client Chunk is missing its Version index mapping"
                    )
                return existing

            mapped_raw = self.db.get(
                ColumnFamily.CLIENT_CHUNK_DEDUP_INDEX, dedup_key
            )
            if mapped_raw is not None:
                try:
                    mapped_chunk_id, end = KeyCodec.decode_string(mapped_raw)
                    if end != len(mapped_raw):
                        raise ValueError("Trailing bytes in dedup mapping")
                except Exception as exc:
                    raise CorruptMetadataError(
                        "Cannot decode Client Chunk dedup mapping"
                    ) from exc
                mapped_entry = self._read_primary_unlocked(object_id, mapped_chunk_id)
                if mapped_entry is None:
                    raise CorruptMetadataError(
                        "Client Chunk dedup mapping references a missing record"
                    )
                if mapped_entry.status is not ClientChunkStatus.INVALID:
                    raise ClientChunkIdentityConflict(
                        "Dedup identity is already mapped to another reusable ChunkID"
                    )

            with self.db.batch() as batch:
                if mapped_raw is not None:
                    batch.delete(ColumnFamily.CLIENT_CHUNK_DEDUP_INDEX, dedup_key)
                batch.put(
                    ColumnFamily.CLIENT_CHUNK_INDEX,
                    primary_key,
                    serialize(self._to_dict(entry)),
                )
                batch.put(
                    ColumnFamily.CLIENT_CHUNK_DEDUP_INDEX,
                    dedup_key,
                    KeyCodec.encode_string(entry.chunk_id),
                )
                batch.put(
                    ColumnFamily.CLIENT_CHUNK_VERSION_INDEX,
                    version_key,
                    b"\x01",
                )
                batch.commit()
            return entry

    def mark_committed(
        self, object_id: str, chunk_id: str, committed_at: int
    ) -> None:
        if isinstance(committed_at, bool) or not isinstance(committed_at, int) or committed_at < 0:
            raise ValueError("committed_at must be a non-negative integer")
        with self.lock_manager.lock_for(object_id):
            entry = self._read_primary_unlocked(object_id, chunk_id)
            if entry is None or entry.status is ClientChunkStatus.INVALID:
                return
            if entry.status is ClientChunkStatus.COMMITTED:
                return
            updated = ClientChunkIndexEntry(
                object_id=entry.object_id,
                chunk_id=entry.chunk_id,
                content_hash=entry.content_hash,
                plaintext_size=entry.plaintext_size,
                origin_version_id=entry.origin_version_id,
                status=ClientChunkStatus.COMMITTED,
                created_at=entry.created_at,
                accepted_at=entry.accepted_at,
                committed_at=committed_at,
            )
            with self.db.batch() as batch:
                batch.put(
                    ColumnFamily.CLIENT_CHUNK_INDEX,
                    self._primary_key(object_id, chunk_id),
                    serialize(self._to_dict(updated)),
                )
                batch.commit()

    def _transition_by_version(
        self,
        object_id: str,
        version_id: str,
        *,
        committed_at: int | None,
    ) -> None:
        prefix = self._version_prefix(object_id, version_id)
        with self.lock_manager.lock_for(object_id):
            indexed = list(
                self.db.iter_prefix(ColumnFamily.CLIENT_CHUNK_VERSION_INDEX, prefix)
            )
            updates: list[tuple[bytes, ClientChunkIndexEntry, bytes]] = []
            for version_key, _ in indexed:
                suffix = version_key[len(prefix):]
                chunk_id, end = KeyCodec.decode_string(suffix)
                if end != len(suffix):
                    raise CorruptMetadataError("Invalid Client Chunk Version index key")
                entry = self._read_primary_unlocked(object_id, chunk_id)
                if entry is None:
                    raise CorruptMetadataError(
                        "Client Chunk Version index references a missing primary record"
                    )
                if entry.status is ClientChunkStatus.INVALID:
                    continue
                if committed_at is None:
                    # COMMITTED is terminal as well: a stale failure replay
                    # must not revoke an already committed Chunk.
                    if entry.status is ClientChunkStatus.COMMITTED:
                        continue
                    updated = ClientChunkIndexEntry(
                        object_id=entry.object_id,
                        chunk_id=entry.chunk_id,
                        content_hash=entry.content_hash,
                        plaintext_size=entry.plaintext_size,
                        origin_version_id=entry.origin_version_id,
                        status=ClientChunkStatus.INVALID,
                        created_at=entry.created_at,
                        accepted_at=entry.accepted_at,
                    )
                elif entry.status is ClientChunkStatus.PENDING:
                    updated = ClientChunkIndexEntry(
                        object_id=entry.object_id,
                        chunk_id=entry.chunk_id,
                        content_hash=entry.content_hash,
                        plaintext_size=entry.plaintext_size,
                        origin_version_id=entry.origin_version_id,
                        status=ClientChunkStatus.COMMITTED,
                        created_at=entry.created_at,
                        accepted_at=entry.accepted_at,
                        committed_at=committed_at,
                    )
                else:
                    continue
                updates.append((version_key, updated, self._primary_key(object_id, chunk_id)))

            if not updates:
                return

            with self.db.batch() as batch:
                for version_key, updated, primary_key in updates:
                    batch.put(
                        ColumnFamily.CLIENT_CHUNK_INDEX,
                        primary_key,
                        serialize(self._to_dict(updated)),
                    )
                    if updated.status is ClientChunkStatus.INVALID:
                        dedup_key = self._dedup_key(updated)
                        mapped_raw = self.db.get(
                            ColumnFamily.CLIENT_CHUNK_DEDUP_INDEX, dedup_key
                        )
                        if mapped_raw == KeyCodec.encode_string(updated.chunk_id):
                            batch.delete(
                                ColumnFamily.CLIENT_CHUNK_DEDUP_INDEX, dedup_key
                            )
                batch.commit()

    def mark_committed_by_version(
        self, object_id: str, version_id: str, committed_at: int
    ) -> None:
        if isinstance(committed_at, bool) or not isinstance(committed_at, int) or committed_at < 0:
            raise ValueError("committed_at must be a non-negative integer")
        self._transition_by_version(
            object_id, version_id, committed_at=committed_at
        )

    def invalidate_by_version(self, object_id: str, version_id: str) -> None:
        self._transition_by_version(object_id, version_id, committed_at=None)
