from __future__ import annotations

import hashlib
from typing import Any

from engram.application.ports.models import (
    EncryptedChunkSubmission,
    EncryptedChunkSubmissionReceipt,
    VersionCandidate,
)
from engram.client.contracts.prepared_submission_repository import (
    PreparedSubmissionRepositoryConflict,
    PreparedSubmissionRepositoryIntegrityError,
)
from engram.client.infrastructure.coordination import (
    ClientPersistenceLockManager,
    shared_client_persistence_lock_manager,
)
from engram.client.infrastructure.prepared_submission import (
    LocalPreparedSubmissionStore,
    PreparedSubmissionStoreConflict,
    PreparedSubmissionStoreIntegrityError,
)
from engram.client.models import (
    PreparedClientSubmission,
    PreparedSubmissionRejectionStage,
    PreparedSubmissionStatus,
    StoredPreparedSubmission,
)
from engram.contract.storage_submission import StorageSubmission
from engram.metadata.database import (
    ColumnFamily,
    KeyCodec,
    MetadataDB,
    decode_bytes,
    deserialize,
    encode_bytes,
    serialize,
)
from engram.metadata.logical.models import ChunkRef, Version, VersionDelta
from engram.metadata.repositories import CorruptMetadataError


class RocksDBPreparedSubmissionRepository:
    """Client-local prepared submission metadata backed by RocksDB + ciphertext FS.

    Metadata is stored in the Client MetadataDB; encrypted chunk bytes remain in
    LocalPreparedSubmissionStore. The Application database is never accessed.
    """

    _SCHEMA_VERSION = 1
    _FIELDS = {
        "schema_version",
        "object_id",
        "version_id",
        "version",
        "delta",
        "storage_submission",
        "encrypted_chunk_root",
        "fingerprint",
        "status",
        "revision",
        "created_at",
        "updated_at",
        "receipt",
        "rejection_stage",
    }

    def __init__(
        self,
        db: MetadataDB,
        payload_store: LocalPreparedSubmissionStore,
        lock_manager: ClientPersistenceLockManager | None = None,
    ) -> None:
        if not isinstance(db, MetadataDB):
            raise TypeError("db must be a MetadataDB")
        if not isinstance(payload_store, LocalPreparedSubmissionStore):
            raise TypeError("payload_store must be a LocalPreparedSubmissionStore")
        self.db = db
        self.payload_store = payload_store
        self.lock_manager = (
            lock_manager
            if lock_manager is not None
            else shared_client_persistence_lock_manager(db)
        )
        if not isinstance(self.lock_manager, ClientPersistenceLockManager):
            raise TypeError("lock_manager must be a ClientPersistenceLockManager")

    @staticmethod
    def _key(version_id: str) -> bytes:
        return KeyCodec.encode_string(version_id)

    @staticmethod
    def _index_key(object_id: str, version_id: str) -> bytes:
        return KeyCodec.encode_string(object_id) + KeyCodec.encode_string(version_id)

    @staticmethod
    def _index_prefix(object_id: str) -> bytes:
        return KeyCodec.encode_string(object_id)

    @staticmethod
    def _version_to_dict(v: Version) -> dict[str, Any]:
        return {
            "version_id": v.version_id,
            "object_id": v.object_id,
            "sequence": v.sequence,
            "parent_version_id": v.parent_version_id,
            "delta_root": encode_bytes(v.delta_root),
            "previous_version_hash": (
                None
                if v.previous_version_hash is None
                else encode_bytes(v.previous_version_hash)
            ),
            "codec": v.codec,
            "writer_public_key": encode_bytes(v.writer_public_key),
            "signature": encode_bytes(v.signature),
            "created_at": v.created_at,
        }

    @staticmethod
    def _version_from_dict(d: dict[str, Any]) -> Version:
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
        if not isinstance(d, dict) or set(d) != expected:
            raise ValueError("Invalid persisted Version fields")
        prev = d["previous_version_hash"]
        return Version(
            version_id=d["version_id"],
            object_id=d["object_id"],
            sequence=d["sequence"],
            parent_version_id=d["parent_version_id"],
            delta_root=decode_bytes(d["delta_root"], "delta_root"),
            previous_version_hash=(
                None if prev is None else decode_bytes(prev, "previous_version_hash")
            ),
            codec=d["codec"],
            writer_public_key=decode_bytes(d["writer_public_key"], "writer_public_key"),
            signature=decode_bytes(d["signature"], "signature"),
            created_at=d["created_at"],
        )

    @staticmethod
    def _delta_to_dict(delta: VersionDelta) -> dict[str, Any]:
        return {
            "object_id": delta.object_id,
            "version_id": delta.version_id,
            "sequence": delta.sequence,
            "added_chunks": [
                {
                    "chunk_ref_id": r.chunk_ref_id,
                    "chunk_id": r.chunk_id,
                    "order_key": r.order_key,
                }
                for r in delta.added_chunks
            ],
            "removed_chunk_ref_ids": list(delta.removed_chunk_ref_ids),
            "created_at": delta.created_at,
        }

    @staticmethod
    def _delta_from_dict(d: dict[str, Any]) -> VersionDelta:
        if not isinstance(d, dict) or set(d) != {
            "object_id",
            "version_id",
            "sequence",
            "added_chunks",
            "removed_chunk_ref_ids",
            "created_at",
        }:
            raise ValueError("Invalid persisted VersionDelta fields")
        if not isinstance(d["added_chunks"], list) or not isinstance(
            d["removed_chunk_ref_ids"], list
        ):
            raise ValueError("Invalid persisted VersionDelta collections")
        refs = tuple(ChunkRef(**r) for r in d["added_chunks"])
        return VersionDelta(
            d["object_id"],
            d["version_id"],
            d["sequence"],
            refs,
            tuple(d["removed_chunk_ref_ids"]),
            d["created_at"],
        )

    @staticmethod
    def _storage_to_dict(s: StorageSubmission) -> dict[str, Any]:
        return {
            "version_id": s.version_id,
            "encrypted_chunk_root": encode_bytes(s.encrypted_chunk_root),
            "signature": encode_bytes(s.signature),
        }

    @staticmethod
    def _storage_from_dict(d: dict[str, Any]) -> StorageSubmission:
        if not isinstance(d, dict) or set(d) != {
            "version_id",
            "encrypted_chunk_root",
            "signature",
        }:
            raise ValueError("Invalid persisted StorageSubmission fields")
        return StorageSubmission(
            d["version_id"],
            decode_bytes(d["encrypted_chunk_root"], "encrypted_chunk_root"),
            decode_bytes(d["signature"], "signature"),
        )

    @staticmethod
    def _receipt_to_dict(
        r: EncryptedChunkSubmissionReceipt | None,
    ) -> dict[str, Any] | None:
        if r is None:
            return None
        return {
            "version_id": r.version_id,
            "submitted_chunk_ids": sorted(r.submitted_chunk_ids),
            "accepted_chunk_count": r.accepted_chunk_count,
            "ciphertext_verified": r.ciphertext_verified,
            "availability_satisfied": r.availability_satisfied,
            "forwarded_to_generation": r.forwarded_to_generation,
        }

    @staticmethod
    def _receipt_from_dict(
        d: dict[str, Any] | None,
    ) -> EncryptedChunkSubmissionReceipt | None:
        if d is None:
            return None
        if not isinstance(d, dict) or set(d) != {
            "version_id",
            "submitted_chunk_ids",
            "accepted_chunk_count",
            "ciphertext_verified",
            "availability_satisfied",
            "forwarded_to_generation",
        }:
            raise ValueError("Invalid persisted submission receipt fields")
        if not isinstance(d["submitted_chunk_ids"], list):
            raise ValueError("Invalid receipt submitted_chunk_ids")
        return EncryptedChunkSubmissionReceipt(
            version_id=d["version_id"],
            submitted_chunk_ids=frozenset(d["submitted_chunk_ids"]),
            accepted_chunk_count=d["accepted_chunk_count"],
            ciphertext_verified=d["ciphertext_verified"],
            availability_satisfied=d["availability_satisfied"],
            forwarded_to_generation=d["forwarded_to_generation"],
        )

    @classmethod
    def _fingerprint(cls, candidate: VersionCandidate, manifest: dict[str, Any]) -> str:
        material = {
            "version": cls._version_to_dict(candidate.version),
            "delta": cls._delta_to_dict(candidate.delta),
            "storage_submission": cls._storage_to_dict(candidate.storage_submission),
            "payload_manifest": manifest,
        }
        return hashlib.sha256(serialize(material)).hexdigest()

    @classmethod
    def _record_to_dict(
        cls, record: StoredPreparedSubmission, fingerprint: str
    ) -> dict[str, Any]:
        prepared = record.prepared
        return {
            "schema_version": cls._SCHEMA_VERSION,
            "object_id": record.object_id,
            "version_id": record.version_id,
            "version": cls._version_to_dict(prepared.candidate.version),
            "delta": cls._delta_to_dict(prepared.candidate.delta),
            "storage_submission": cls._storage_to_dict(
                prepared.candidate.storage_submission
            ),
            "encrypted_chunk_root": encode_bytes(
                prepared.candidate.storage_submission.encrypted_chunk_root
            ),
            "fingerprint": fingerprint,
            "status": record.status.value,
            "revision": record.revision,
            "created_at": record.created_at,
            "updated_at": record.updated_at,
            "receipt": cls._receipt_to_dict(record.receipt),
            "rejection_stage": (
                None if record.rejection_stage is None else record.rejection_stage.value
            ),
        }

    def _decode_record(self, raw: bytes) -> tuple[StoredPreparedSubmission, str]:
        try:
            d = deserialize(raw)
            if not isinstance(d, dict) or set(d) != self._FIELDS:
                raise ValueError("Invalid prepared submission record fields")
            if d["schema_version"] != self._SCHEMA_VERSION:
                raise ValueError("Unsupported prepared submission schema version")
            version = self._version_from_dict(d["version"])
            delta = self._delta_from_dict(d["delta"])
            storage = self._storage_from_dict(d["storage_submission"])
            if (
                d["object_id"] != version.object_id
                or d["version_id"] != version.version_id
            ):
                raise ValueError("Persisted submission identity mismatch")
            if (
                decode_bytes(d["encrypted_chunk_root"], "encrypted_chunk_root")
                != storage.encrypted_chunk_root
            ):
                raise ValueError("Persisted encrypted root mismatch")
            chunks = self.payload_store.load(version.object_id, version.version_id)
            manifest = self.payload_store.read_manifest(
                version.object_id, version.version_id
            )
            if manifest["encrypted_chunk_root"] != storage.encrypted_chunk_root.hex():
                raise ValueError("Filesystem manifest root differs from metadata")
            candidate = VersionCandidate(version, delta, storage)
            prepared = PreparedClientSubmission(
                candidate, EncryptedChunkSubmission(delta, storage, chunks)
            )
            fingerprint = self._fingerprint(candidate, manifest)
            if fingerprint != d["fingerprint"]:
                raise ValueError("Prepared submission fingerprint mismatch")
            stage = d["rejection_stage"]
            record = StoredPreparedSubmission(
                prepared=prepared,
                status=PreparedSubmissionStatus(d["status"]),
                revision=d["revision"],
                created_at=d["created_at"],
                updated_at=d["updated_at"],
                receipt=self._receipt_from_dict(d["receipt"]),
                rejection_stage=(
                    None if stage is None else PreparedSubmissionRejectionStage(stage)
                ),
            )
            return record, fingerprint
        except (PreparedSubmissionStoreIntegrityError, FileNotFoundError) as exc:
            raise PreparedSubmissionRepositoryIntegrityError(str(exc)) from exc
        except Exception as exc:
            if isinstance(exc, PreparedSubmissionRepositoryIntegrityError):
                raise
            raise PreparedSubmissionRepositoryIntegrityError(
                f"Corrupt prepared submission metadata: {exc}"
            ) from exc

    def save_prepared(
        self, prepared: PreparedClientSubmission, *, created_at: int
    ) -> StoredPreparedSubmission:
        if not isinstance(prepared, PreparedClientSubmission):
            raise TypeError("prepared must be a PreparedClientSubmission")
        object_id, version_id = (
            prepared.candidate.version.object_id,
            prepared.version_id,
        )
        if (
            isinstance(created_at, bool)
            or not isinstance(created_at, int)
            or created_at < prepared.candidate.version.created_at
        ):
            raise ValueError(
                "created_at must be an integer not earlier than Version.created_at"
            )
        # The VersionID lock protects global uniqueness; the Object lock makes
        # the returned checkpoint consistent with concurrent lifecycle updates.
        with self.lock_manager.lock_for(f"prepared-submission:{version_id}"):
            with self.lock_manager.lock_for(object_id):
                try:
                    manifest = self.payload_store.save(
                        object_id,
                        version_id,
                        prepared.encrypted_chunks,
                        prepared.candidate.storage_submission.encrypted_chunk_root,
                    )
                except PreparedSubmissionStoreConflict as exc:
                    raise PreparedSubmissionRepositoryConflict(str(exc)) from exc
                fingerprint = self._fingerprint(prepared.candidate, manifest)
                key = self._key(version_id)
                existing = self.db.get(ColumnFamily.CLIENT_PREPARED_SUBMISSIONS, key)
                if existing is not None:
                    record, existing_fingerprint = self._decode_record(existing)
                    if (
                        record.object_id != object_id
                        or existing_fingerprint != fingerprint
                    ):
                        raise PreparedSubmissionRepositoryConflict(
                            "VersionID already exists with a different Object or payload"
                        )
                    return record
                record = StoredPreparedSubmission(
                    prepared,
                    PreparedSubmissionStatus.PREPARED,
                    0,
                    created_at,
                    created_at,
                )
                payload = serialize(self._record_to_dict(record, fingerprint))
                index_key = self._index_key(object_id, version_id)
                with self.db.batch() as batch:
                    batch.put(ColumnFamily.CLIENT_PREPARED_SUBMISSIONS, key, payload)
                    batch.put(
                        ColumnFamily.CLIENT_PREPARED_SUBMISSION_INDEX, index_key, b"1"
                    )
                    batch.commit()
                return record

    def get(self, object_id: str, version_id: str) -> StoredPreparedSubmission | None:
        if (
            not isinstance(object_id, str)
            or not object_id
            or not isinstance(version_id, str)
            or not version_id
        ):
            raise ValueError("object_id and version_id must be non-empty strings")
        raw = self.db.get(
            ColumnFamily.CLIENT_PREPARED_SUBMISSIONS, self._key(version_id)
        )
        if raw is None:
            return None
        record, _ = self._decode_record(raw)
        if record.object_id != object_id:
            return None
        return record

    def get_by_version_id(self, version_id: str) -> StoredPreparedSubmission | None:
        if not isinstance(version_id, str) or not version_id:
            raise ValueError("version_id must be a non-empty string")
        raw = self.db.get(
            ColumnFamily.CLIENT_PREPARED_SUBMISSIONS, self._key(version_id)
        )
        if raw is None:
            return None
        record, _ = self._decode_record(raw)
        return record

    def transition(
        self,
        object_id: str,
        version_id: str,
        *,
        expected_status: PreparedSubmissionStatus,
        expected_revision: int,
        new_status: PreparedSubmissionStatus,
        updated_at: int,
        receipt: EncryptedChunkSubmissionReceipt | None = None,
        rejection_stage: PreparedSubmissionRejectionStage | None = None,
    ) -> StoredPreparedSubmission:
        if not isinstance(expected_status, PreparedSubmissionStatus) or not isinstance(
            new_status, PreparedSubmissionStatus
        ):
            raise TypeError(
                "expected_status and new_status must be PreparedSubmissionStatus values"
            )
        if (
            isinstance(expected_revision, bool)
            or not isinstance(expected_revision, int)
            or expected_revision < 0
        ):
            raise ValueError("expected_revision must be a non-negative integer")
        if (
            isinstance(updated_at, bool)
            or not isinstance(updated_at, int)
            or updated_at < 0
        ):
            raise ValueError("updated_at must be a non-negative integer")
        allowed = {
            PreparedSubmissionStatus.PREPARED: {
                PreparedSubmissionStatus.ADMITTED,
                PreparedSubmissionStatus.REJECTED,
            },
            PreparedSubmissionStatus.ADMITTED: {
                PreparedSubmissionStatus.SUBMITTED,
                PreparedSubmissionStatus.REJECTED,
            },
            PreparedSubmissionStatus.SUBMITTED: {PreparedSubmissionStatus.RECONCILED},
            PreparedSubmissionStatus.RECONCILED: set(),
            PreparedSubmissionStatus.REJECTED: set(),
        }
        if new_status not in allowed[expected_status]:
            raise PreparedSubmissionRepositoryConflict(
                f"Illegal lifecycle transition: {expected_status.value} -> {new_status.value}"
            )
        with self.lock_manager.lock_for(object_id):
            current = self.get(object_id, version_id)
            if current is None:
                raise PreparedSubmissionRepositoryConflict(
                    "Prepared submission does not exist for Object"
                )
            if (
                current.status is not expected_status
                or current.revision != expected_revision
            ):
                raise PreparedSubmissionRepositoryConflict(
                    "Prepared submission checkpoint changed (CAS conflict)"
                )
            if updated_at < current.updated_at:
                raise ValueError("updated_at must not move backwards")
            effective_receipt = receipt
            if new_status is PreparedSubmissionStatus.RECONCILED:
                if receipt is not None and receipt != current.receipt:
                    raise PreparedSubmissionRepositoryConflict(
                        "RECONCILED must preserve the SUBMITTED receipt"
                    )
                effective_receipt = current.receipt
            updated = StoredPreparedSubmission(
                prepared=current.prepared,
                status=new_status,
                revision=current.revision + 1,
                created_at=current.created_at,
                updated_at=updated_at,
                receipt=effective_receipt,
                rejection_stage=rejection_stage,
            )
            # Keep the immutable payload fingerprint while changing only checkpoint metadata.
            manifest = self.payload_store.read_manifest(object_id, version_id)
            fingerprint = self._fingerprint(current.prepared.candidate, manifest)
            with self.db.batch() as batch:
                batch.put(
                    ColumnFamily.CLIENT_PREPARED_SUBMISSIONS,
                    self._key(version_id),
                    serialize(self._record_to_dict(updated, fingerprint)),
                )
                batch.commit()
            return updated

    def list_resumable(
        self, object_id: str | None = None
    ) -> tuple[StoredPreparedSubmission, ...]:
        statuses = {
            PreparedSubmissionStatus.PREPARED,
            PreparedSubmissionStatus.ADMITTED,
            PreparedSubmissionStatus.SUBMITTED,
        }
        if object_id is not None:
            if not isinstance(object_id, str) or not object_id:
                raise ValueError("object_id must be a non-empty string or None")
            rows = self.db.iter_prefix(
                ColumnFamily.CLIENT_PREPARED_SUBMISSION_INDEX,
                self._index_prefix(object_id),
            )
            version_ids = []
            for key, _ in rows:
                found_object, offset = KeyCodec.decode_string(key)
                version_id, end = KeyCodec.decode_string(key, offset)
                if end != len(key) or found_object != object_id:
                    raise CorruptMetadataError("Invalid prepared submission index key")
                version_ids.append(version_id)
        else:
            # Primary keys are VersionIDs; iterate the complete Client-local CF.
            version_ids = []
            for key, _ in self.db.iter_prefix(
                ColumnFamily.CLIENT_PREPARED_SUBMISSIONS, b""
            ):
                version_id, end = KeyCodec.decode_string(key)
                if end != len(key):
                    raise CorruptMetadataError(
                        "Invalid prepared submission primary key"
                    )
                version_ids.append(version_id)
        result = []
        for version_id in version_ids:
            record = self.get_by_version_id(version_id)
            if record is not None and record.status in statuses:
                result.append(record)
        return tuple(
            sorted(
                result,
                key=lambda item: (item.created_at, item.object_id, item.version_id),
            )
        )

    def list_recovery_identities(self) -> tuple[tuple[str, str], ...]:
        """List ObjectID/VersionID pairs without opening filesystem payloads.

        Recovery uses this method to compare the RocksDB inventory with the
        filesystem inventory even when an individual payload is missing or
        corrupt. Full record and payload validation remains the responsibility
        of ``get_by_version_id``.
        """
        identities: list[tuple[str, str]] = []
        for key, raw in self.db.iter_prefix(
            ColumnFamily.CLIENT_PREPARED_SUBMISSIONS, b""
        ):
            try:
                version_id, end = KeyCodec.decode_string(key)
                value = deserialize(raw)
                if (
                    end != len(key)
                    or not isinstance(value, dict)
                    or value.get("version_id") != version_id
                    or not isinstance(value.get("object_id"), str)
                    or not value["object_id"]
                ):
                    raise ValueError("Invalid prepared submission identity")
                identities.append((value["object_id"], version_id))
            except Exception as exc:
                raise CorruptMetadataError(
                    f"Cannot enumerate prepared submission metadata: {exc}"
                ) from exc
        return tuple(sorted(identities))
