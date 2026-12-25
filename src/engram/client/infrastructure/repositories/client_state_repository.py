from __future__ import annotations

from threading import RLock

from engram.client.contracts.client_state_repository import (
    ClientStateRepositoryConflict,
)
from engram.client.infrastructure.coordination import ClientPersistenceLockManager
from engram.client.models import ClientObjectState, ClientPendingVersion
from engram.metadata.database import ColumnFamily, KeyCodec, MetadataDB
from engram.metadata.database.serialization import (
    decode_bytes,
    deserialize,
    encode_bytes,
    serialize,
)
from engram.metadata.logical.models import ChunkRef, Version
from engram.metadata.repositories import CorruptMetadataError


_LOCK_MANAGER_INIT = RLock()


class RocksDBClientStateRepository:
    """RocksDB implementation of ClientStateRepository.

    The supplied MetadataDB must belong to the Client's own database path.
    This repository never opens, receives, or accesses the Application DB.
    """

    _SCHEMA_VERSION = 1
    _FIELDS = {
        "schema_version",
        "object_id",
        "revision",
        "committed_head_version",
        "committed_chunk_refs",
        "pending_versions",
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
            # Repositories sharing one MetadataDB object must also share the
            # same lock manager; otherwise two repository instances could race
            # between the revision read and the batch write.
            with _LOCK_MANAGER_INIT:
                shared = getattr(db, "_client_persistence_lock_manager", None)
                if shared is None:
                    shared = ClientPersistenceLockManager()
                    setattr(db, "_client_persistence_lock_manager", shared)
                self.lock_manager = shared

    @staticmethod
    def _version_to_dict(version: Version | None) -> dict | None:
        if version is None:
            return None
        return {
            "version_id": version.version_id,
            "object_id": version.object_id,
            "sequence": version.sequence,
            "parent_version_id": version.parent_version_id,
            "delta_root": encode_bytes(version.delta_root),
            "previous_version_hash": (
                None
                if version.previous_version_hash is None
                else encode_bytes(version.previous_version_hash)
            ),
            "codec": version.codec,
            "writer_public_key": encode_bytes(version.writer_public_key),
            "signature": encode_bytes(version.signature),
            "created_at": version.created_at,
        }

    @staticmethod
    def _version_from_dict(data: dict) -> Version:
        expected = {
            "version_id",
            "object_id",
            "sequence",
            "parent_version_id",
            "delta_root",
            "previous_version_hash",
            "codec",
            "writer_public_key",
            "signature",
            "created_at",
        }
        if not isinstance(data, dict) or data.keys() != expected:
            raise ValueError("Invalid Version fields")
        previous_hash = data["previous_version_hash"]
        return Version(
            version_id=data["version_id"],
            object_id=data["object_id"],
            sequence=data["sequence"],
            parent_version_id=data["parent_version_id"],
            delta_root=decode_bytes(data["delta_root"], "delta_root"),
            previous_version_hash=(
                None
                if previous_hash is None
                else decode_bytes(previous_hash, "previous_version_hash")
            ),
            codec=data["codec"],
            writer_public_key=decode_bytes(
                data["writer_public_key"], "writer_public_key"
            ),
            signature=decode_bytes(data["signature"], "signature"),
            created_at=data["created_at"],
        )

    @staticmethod
    def _chunk_ref_to_dict(ref: ChunkRef) -> dict:
        return {
            "chunk_ref_id": ref.chunk_ref_id,
            "chunk_id": ref.chunk_id,
            "order_key": ref.order_key,
        }

    @staticmethod
    def _chunk_ref_from_dict(data: dict) -> ChunkRef:
        if not isinstance(data, dict) or data.keys() != {
            "chunk_ref_id", "chunk_id", "order_key"
        }:
            raise ValueError("Invalid ChunkRef fields")
        return ChunkRef(
            chunk_ref_id=data["chunk_ref_id"],
            chunk_id=data["chunk_id"],
            order_key=data["order_key"],
        )

    @classmethod
    def _to_dict(cls, state: ClientObjectState) -> dict:
        if not isinstance(state, ClientObjectState):
            raise TypeError("state must be a ClientObjectState")
        return {
            "schema_version": cls._SCHEMA_VERSION,
            "object_id": state.object_id,
            "revision": state.revision,
            "committed_head_version": cls._version_to_dict(
                state.committed_head_version
            ),
            "committed_chunk_refs": [
                cls._chunk_ref_to_dict(ref) for ref in state.committed_chunk_refs
            ],
            "pending_versions": [
                {
                    "version": cls._version_to_dict(pending.version),
                    "resulting_chunk_refs": [
                        cls._chunk_ref_to_dict(ref)
                        for ref in pending.resulting_chunk_refs
                    ],
                    "accepted_at": pending.accepted_at,
                }
                for pending in state.pending_versions
            ],
        }

    @classmethod
    def _from_dict(cls, data: dict) -> ClientObjectState:
        if not isinstance(data, dict) or data.keys() != cls._FIELDS:
            raise ValueError("Invalid ClientObjectState fields")
        if (
            isinstance(data["schema_version"], bool)
            or not isinstance(data["schema_version"], int)
            or data["schema_version"] != cls._SCHEMA_VERSION
        ):
            raise ValueError(
                f"Unsupported ClientObjectState schema version: {data['schema_version']!r}"
            )
        if not isinstance(data["committed_chunk_refs"], list):
            raise ValueError("committed_chunk_refs must be a list")
        if not isinstance(data["pending_versions"], list):
            raise ValueError("pending_versions must be a list")

        committed_version_data = data["committed_head_version"]
        committed_version = (
            None
            if committed_version_data is None
            else cls._version_from_dict(committed_version_data)
        )
        committed_refs = tuple(
            cls._chunk_ref_from_dict(item) for item in data["committed_chunk_refs"]
        )

        pending_versions = []
        for item in data["pending_versions"]:
            if not isinstance(item, dict) or item.keys() != {
                "version", "resulting_chunk_refs", "accepted_at"
            }:
                raise ValueError("Invalid ClientPendingVersion fields")
            if not isinstance(item["resulting_chunk_refs"], list):
                raise ValueError("resulting_chunk_refs must be a list")
            version_data = item["version"]
            if version_data is None:
                raise ValueError("pending Version cannot be null")
            pending_versions.append(
                ClientPendingVersion(
                    version=cls._version_from_dict(version_data),
                    resulting_chunk_refs=tuple(
                        cls._chunk_ref_from_dict(ref)
                        for ref in item["resulting_chunk_refs"]
                    ),
                    accepted_at=item["accepted_at"],
                )
            )

        return ClientObjectState(
            object_id=data["object_id"],
            committed_head_version=committed_version,
            committed_chunk_refs=committed_refs,
            pending_versions=tuple(pending_versions),
            revision=data["revision"],
        )

    @staticmethod
    def _key(object_id: str) -> bytes:
        if not isinstance(object_id, str) or not object_id:
            raise ValueError("object_id must be a non-empty string")
        return KeyCodec.encode_string(object_id)

    def _read_unlocked(self, object_id: str) -> ClientObjectState | None:
        raw = self.db.get(ColumnFamily.CLIENT_OBJECT_STATES, self._key(object_id))
        if raw is None:
            return None
        try:
            data = deserialize(raw)
            state = self._from_dict(data)
            if state.object_id != object_id:
                raise ValueError("ClientObjectState object_id does not match key")
            return state
        except Exception as exc:
            if isinstance(exc, CorruptMetadataError):
                raise
            raise CorruptMetadataError(
                f"Cannot decode ClientObjectState for Object {object_id!r}"
            ) from exc

    def get(self, object_id: str) -> ClientObjectState | None:
        self._key(object_id)
        return self._read_unlocked(object_id)

    def save(self, state: ClientObjectState) -> None:
        if not isinstance(state, ClientObjectState):
            raise TypeError("state must be a ClientObjectState")
        if state.revision != 0:
            raise ValueError("initial ClientObjectState revision must be 0")

        key = self._key(state.object_id)
        with self.lock_manager.lock_for(state.object_id):
            if self.db.get(ColumnFamily.CLIENT_OBJECT_STATES, key) is not None:
                raise ClientStateRepositoryConflict(
                    f"Client state for Object {state.object_id!r} already exists"
                )
            with self.db.batch() as batch:
                batch.put(
                    ColumnFamily.CLIENT_OBJECT_STATES,
                    key,
                    serialize(self._to_dict(state)),
                )
                batch.commit()

    def replace(
        self,
        state: ClientObjectState,
        expected_revision: int,
    ) -> None:
        if not isinstance(state, ClientObjectState):
            raise TypeError("state must be a ClientObjectState")
        if (
            isinstance(expected_revision, bool)
            or not isinstance(expected_revision, int)
            or expected_revision < 0
        ):
            raise ValueError("expected_revision must be a non-negative integer")
        if state.revision != expected_revision + 1:
            raise ValueError("replacement revision must equal expected_revision + 1")

        key = self._key(state.object_id)
        with self.lock_manager.lock_for(state.object_id):
            current = self._read_unlocked(state.object_id)
            if current is None:
                raise ClientStateRepositoryConflict(
                    f"Client state for Object {state.object_id!r} does not exist"
                )
            if current.revision != expected_revision:
                raise ClientStateRepositoryConflict(
                    "Client state revision conflict: "
                    f"expected {expected_revision}, found {current.revision}"
                )
            with self.db.batch() as batch:
                batch.put(
                    ColumnFamily.CLIENT_OBJECT_STATES,
                    key,
                    serialize(self._to_dict(state)),
                )
                batch.commit()
