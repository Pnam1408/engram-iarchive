"""Durable filesystem-backed Generation Buffer.

Persistence order for a new batch is deliberately record-first:

1. append serialized records to payload.dat;
2. fsync payload.dat;
3. append one journal BATCH_COMMIT and fsync journal.log;
4. apply the committed records to the rebuildable SQLite index.

The journal is the commit authority. SQLite is only a projection.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from pathlib import Path
from typing import Iterable
from uuid import UUID, uuid4

from engram.processing.artifacts import EncryptedChunk, GenerationPayload, PayloadRecord
from engram.processing.payload import PAYLOAD_FORMAT_VERSION
from engram.processing.payload.format import encode_record

from .index import SQLiteGenerationBufferIndex
from .journal import (
    JournalCorruptedError,
    JournalTailNeedsRecoveryError,
    LocalGenerationJournal,
)
from .models import (
    BufferAppendResult,
    BufferRecord,
    BufferSnapshot,
    GenerationBufferState,
)


_MANIFEST_VERSION = 1
_EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


class GenerationBufferError(Exception):
    """Base error for local Generation Buffer operations."""


class GenerationBufferConflictError(GenerationBufferError):
    """A logical chunk identity was reused with different serialized bytes."""


class GenerationBufferRecoveryRequiredError(GenerationBufferError):
    """The buffer needs recovery before it can accept further operations."""


class GenerationBufferCorruptedError(GenerationBufferError):
    """Committed journal metadata and durable payload bytes disagree."""


class LocalGenerationBuffer:
    """Persistent append-only buffer for exactly one Generation.

    ``root`` is the parent directory. Each Generation gets its own directory:
    ``root/<generation_id>/{payload.dat,journal.log,index.sqlite3,buffer_manifest.json}``.

    Thread-safe within one process. Cross-process coordination must be provided
    by the Generation Manager/coordinator.
    """

    def __init__(self, root: str | Path, generation_id: str) -> None:
        self._generation_id = _validate_uuid4(generation_id, "generation_id")
        self._directory = Path(root) / self._generation_id
        self._directory.mkdir(parents=True, exist_ok=True)
        self._payload_path = self._directory / "payload.dat"
        self._journal_path = self._directory / "journal.log"
        self._index_path = self._directory / "index.sqlite3"
        self._manifest_path = self._directory / "buffer_manifest.json"
        self._lock = threading.RLock()
        self._payload_path.touch(exist_ok=True)

        self._journal = LocalGenerationJournal(self._journal_path, self._generation_id)
        self._index = SQLiteGenerationBufferIndex(self._index_path, self._generation_id)
        self._state = GenerationBufferState.OPEN
        self._load_or_create_manifest()
        self._validate_startup_state()

    @property
    def generation_id(self) -> str:
        return self._generation_id

    @property
    def directory(self) -> Path:
        return self._directory

    @property
    def payload_path(self) -> Path:
        return self._payload_path

    @property
    def journal_path(self) -> Path:
        return self._journal_path

    @property
    def index_path(self) -> Path:
        return self._index_path

    @property
    def state(self) -> GenerationBufferState:
        with self._lock:
            return self._state

    def close(self) -> None:
        with self._lock:
            self._index.close()

    def __enter__(self) -> "LocalGenerationBuffer":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def append_batch(self, chunks: Iterable[EncryptedChunk]) -> BufferAppendResult:
        """Append a batch atomically at the journal-commit boundary.

        Exact retries are idempotent. A request may contain existing and new
        identities; existing records are returned in their original positions,
        while all new records are committed together as one journal batch.
        Conflicting content rejects the request before any payload write.
        """
        batch = tuple(chunks)
        if not batch:
            raise ValueError("chunks must not be empty")
        if any(not isinstance(chunk, EncryptedChunk) for chunk in batch):
            raise TypeError("chunks must contain only EncryptedChunk values")

        identities = [(chunk.object_id, chunk.chunk_id) for chunk in batch]
        if len(identities) != len(set(identities)):
            raise GenerationBufferConflictError("batch contains duplicate logical chunk identities")

        # Serialize and hash everything before touching durable state.
        encoded: list[bytes] = []
        for chunk in batch:
            try:
                encoded.append(encode_record(chunk))
            except Exception as exc:
                raise GenerationBufferError("failed to serialize an EncryptedChunk") from exc

        with self._lock:
            self._ensure_writable()
            result_by_identity: dict[tuple[str, str], BufferRecord] = {}
            new_items: list[tuple[EncryptedChunk, bytes]] = []

            for chunk, raw in zip(batch, encoded, strict=True):
                identity = (chunk.object_id, chunk.chunk_id)
                existing = self._index.get_by_identity(*identity)
                if existing is None:
                    new_items.append((chunk, raw))
                    continue
                if existing.length != len(raw) or existing.record_hash != hashlib.sha256(raw).digest():
                    raise GenerationBufferConflictError(
                        "logical chunk identity already exists with different serialized content"
                    )
                # Verify bytes too; this catches payload corruption even if the
                # index row itself looks plausible.
                if self._read_record_bytes(existing) != raw:
                    self._state = GenerationBufferState.CORRUPTED
                    self._persist_manifest()
                    raise GenerationBufferCorruptedError("indexed payload record differs from retry content")
                result_by_identity[identity] = existing

            # A request is either a complete idempotent retry (all records
            # already committed) or a fresh batch (none committed). Reject a
            # partially overlapping request so batch semantics stay explicit.
            if result_by_identity and new_items:
                raise GenerationBufferConflictError(
                    "batch partially overlaps committed records; retry the original batch "
                    "or submit only the remaining records"
                )

            appended_records: tuple[BufferRecord, ...] = ()
            if new_items:
                scan = self._journal.scan()
                if scan.has_incomplete_tail:
                    self._state = GenerationBufferState.RECOVERY_REQUIRED
                    self._persist_manifest()
                    raise GenerationBufferRecoveryRequiredError("journal has an incomplete tail")
                payload_size = self._payload_path.stat().st_size
                if payload_size != scan.payload_size:
                    self._state = GenerationBufferState.RECOVERY_REQUIRED
                    self._persist_manifest()
                    raise GenerationBufferRecoveryRequiredError(
                        "payload size differs from committed journal boundary"
                    )

                start_offset = scan.payload_size
                start_index = scan.record_count
                new_records: list[BufferRecord] = []
                offset = start_offset
                for index, (chunk, raw) in enumerate(new_items, start=start_index):
                    new_records.append(
                        BufferRecord(
                            generation_id=self._generation_id,
                            record_id=str(uuid4()),
                            record_index=index,
                            object_id=chunk.object_id,
                            chunk_id=chunk.chunk_id,
                            offset=offset,
                            length=len(raw),
                            record_hash=hashlib.sha256(raw).digest(),
                        )
                    )
                    offset += len(raw)
                appended_records = tuple(new_records)

                # Record-first: payload durability precedes journal commit.
                try:
                    self._append_payload_bytes(b"".join(raw for _, raw in new_items))
                except Exception:
                    self._truncate_payload(start_offset)
                    raise

                try:
                    self._journal.append_batch_commit(appended_records)
                except Exception as exc:
                    # A journal write/fsync failure is ambiguous: it may have
                    # reached durable storage. Do not truncate payload here.
                    self._state = GenerationBufferState.RECOVERY_REQUIRED
                    self._persist_manifest()
                    raise GenerationBufferRecoveryRequiredError(
                        "journal commit outcome is uncertain; recovery is required"
                    ) from exc

                try:
                    self._index.apply_batch(appended_records)
                except Exception as exc:
                    # Journal commit is durable. Keep payload and journal intact;
                    # recovery will rebuild the SQLite projection.
                    self._state = GenerationBufferState.RECOVERY_REQUIRED
                    self._persist_manifest()
                    raise GenerationBufferRecoveryRequiredError(
                        "batch committed to journal but SQLite index update failed"
                    ) from exc

                for record in appended_records:
                    result_by_identity[(record.object_id, record.chunk_id)] = record

            ordered_records = tuple(result_by_identity[identity] for identity in identities)
            return BufferAppendResult(
                generation_id=self._generation_id,
                records=ordered_records,
                appended_count=len(appended_records),
                duplicate_count=len(batch) - len(appended_records),
            )

    def get_record(self, object_id: str, chunk_id: str) -> BufferRecord | None:
        with self._lock:
            self._ensure_not_corrupted()
            return self._index.get_by_identity(object_id, chunk_id)

    def get_record_by_id(self, record_id: str) -> BufferRecord | None:
        with self._lock:
            self._ensure_not_corrupted()
            return self._index.get_by_record_id(record_id)

    def iter_records(self) -> tuple[BufferRecord, ...]:
        """Return an immutable, payload-ordered record collection."""
        with self._lock:
            self._ensure_not_corrupted()
            return self._index.list_records()

    def get_snapshot(self) -> BufferSnapshot:
        with self._lock:
            self._ensure_not_corrupted()
            scan = self._journal.scan()
            if scan.has_incomplete_tail:
                raise GenerationBufferRecoveryRequiredError("journal has an incomplete tail")
            records = self._index.list_records()
            if len(records) != scan.record_count:
                raise GenerationBufferRecoveryRequiredError("SQLite index is not synchronized with journal")
            payload = self._payload_path.read_bytes()
            if len(payload) != scan.payload_size:
                raise GenerationBufferCorruptedError("payload size differs from journal")
            self._verify_records_bytes(records, payload)
            return BufferSnapshot(
                generation_id=self._generation_id,
                state=self._state,
                entry_count=len(records),
                payload_size=len(payload),
                payload_sha256=hashlib.sha256(payload).hexdigest(),
                format_version=PAYLOAD_FORMAT_VERSION,
                records=records,
            )

    def read_payload(self) -> GenerationPayload:
        """Materialize the complete payload for the current in-memory RS encoder."""
        with self._lock:
            snapshot = self.get_snapshot()
            data = self._payload_path.read_bytes()
            payload_records = tuple(
                PayloadRecord(
                    record_index=record.record_index,
                    object_id=record.object_id,
                    chunk_id=record.chunk_id,
                    offset=record.offset,
                    length=record.length,
                    record_hash=record.record_hash,
                )
                for record in snapshot.records
            )
            return GenerationPayload(
                data=data,
                records=payload_records,
                format_version=snapshot.format_version,
                sha256=snapshot.payload_sha256,
            )

    def seal(self) -> BufferSnapshot:
        """Make the local buffer immutable and persist that state atomically."""
        with self._lock:
            self._ensure_writable()
            snapshot = self.get_snapshot()
            self._state = GenerationBufferState.SEALED
            self._persist_manifest()
            return self.get_snapshot()

    def recover(self) -> int:
        """Reconcile an interrupted record-first append and rebuild SQLite.

        Returns the number of uncommitted payload bytes removed. A committed
        journal boundary extending beyond payload.dat is treated as corruption.
        """
        with self._lock:
            if self._state == GenerationBufferState.CORRUPTED:
                raise GenerationBufferCorruptedError("corrupted buffer cannot be auto-recovered")
            try:
                scan = self._journal.scan()
            except JournalCorruptedError as exc:
                self._state = GenerationBufferState.CORRUPTED
                self._persist_manifest()
                raise GenerationBufferCorruptedError("journal is corrupted") from exc

            if scan.has_incomplete_tail:
                self._journal.truncate_incomplete_tail()
                scan = self._journal.scan()
            actual_size = self._payload_path.stat().st_size
            if actual_size < scan.payload_size:
                self._state = GenerationBufferState.CORRUPTED
                self._persist_manifest()
                raise GenerationBufferCorruptedError(
                    "payload is shorter than the committed journal boundary"
                )
            removed = actual_size - scan.payload_size
            if removed:
                self._truncate_payload(scan.payload_size)

            records = tuple(record for entry in scan.entries for record in entry.records)
            payload = self._payload_path.read_bytes()
            try:
                self._verify_records_bytes(records, payload)
                self._index.rebuild(records)
            except Exception as exc:
                self._state = GenerationBufferState.CORRUPTED
                self._persist_manifest()
                raise GenerationBufferCorruptedError("payload or journal records failed verification") from exc

            if self._state == GenerationBufferState.RECOVERY_REQUIRED:
                self._state = GenerationBufferState.OPEN
                self._persist_manifest()
            return removed

    def _append_payload_bytes(self, data: bytes) -> None:
        fd = os.open(self._payload_path, os.O_WRONLY | os.O_APPEND)
        try:
            _write_all(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)

    def _truncate_payload(self, size: int) -> None:
        with self._payload_path.open("r+b") as stream:
            stream.truncate(size)
            stream.flush()
            os.fsync(stream.fileno())

    def _read_record_bytes(self, record: BufferRecord) -> bytes:
        with self._payload_path.open("rb") as stream:
            stream.seek(record.offset)
            raw = stream.read(record.length)
        if len(raw) != record.length or hashlib.sha256(raw).digest() != record.record_hash:
            self._state = GenerationBufferState.CORRUPTED
            self._persist_manifest()
            raise GenerationBufferCorruptedError("payload record hash mismatch")
        return raw

    @staticmethod
    def _verify_records_bytes(records: tuple[BufferRecord, ...], payload: bytes) -> None:
        for record in records:
            raw = payload[record.offset : record.offset + record.length]
            if len(raw) != record.length or hashlib.sha256(raw).digest() != record.record_hash:
                raise GenerationBufferCorruptedError(
                    f"record {record.record_id} does not match its committed hash"
                )

    def _load_or_create_manifest(self) -> None:
        if not self._manifest_path.exists():
            self._persist_manifest()
            return
        try:
            payload = json.loads(self._manifest_path.read_text(encoding="utf-8"))
            if set(payload) != {"manifest_version", "generation_id", "state", "format_version"}:
                raise ValueError("unexpected manifest fields")
            if payload["manifest_version"] != _MANIFEST_VERSION:
                raise ValueError("unsupported manifest version")
            if payload["generation_id"] != self._generation_id:
                raise ValueError("manifest belongs to another Generation")
            if payload["format_version"] != PAYLOAD_FORMAT_VERSION:
                raise ValueError("unsupported payload format version")
            self._state = GenerationBufferState(payload["state"])
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            self._state = GenerationBufferState.CORRUPTED
            raise GenerationBufferCorruptedError("buffer manifest is invalid") from exc

    def _persist_manifest(self) -> None:
        payload = {
            "manifest_version": _MANIFEST_VERSION,
            "generation_id": self._generation_id,
            "state": self._state.value,
            "format_version": PAYLOAD_FORMAT_VERSION,
        }
        temporary = self._manifest_path.with_suffix(".tmp")
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            _write_all(fd, raw)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temporary, self._manifest_path)
        _fsync_directory(self._directory)

    def _validate_startup_state(self) -> None:
        if self._state == GenerationBufferState.CORRUPTED:
            return
        try:
            scan = self._journal.scan()
        except JournalCorruptedError:
            self._state = GenerationBufferState.CORRUPTED
            self._persist_manifest()
            return
        payload_size = self._payload_path.stat().st_size
        if scan.has_incomplete_tail or payload_size != scan.payload_size:
            self._state = GenerationBufferState.RECOVERY_REQUIRED
            self._persist_manifest()
            return
        committed = tuple(record for entry in scan.entries for record in entry.records)
        indexed = self._index.list_records()
        if indexed != committed:
            self._index.rebuild(committed)

    def _ensure_writable(self) -> None:
        if self._state == GenerationBufferState.SEALED:
            raise GenerationBufferError("sealed Generation Buffer is immutable")
        if self._state == GenerationBufferState.CORRUPTED:
            raise GenerationBufferCorruptedError("Generation Buffer is corrupted")
        if self._state == GenerationBufferState.RECOVERY_REQUIRED:
            raise GenerationBufferRecoveryRequiredError("Generation Buffer recovery is required")

    def _ensure_not_corrupted(self) -> None:
        if self._state == GenerationBufferState.CORRUPTED:
            raise GenerationBufferCorruptedError("Generation Buffer is corrupted")
        if self._state == GenerationBufferState.RECOVERY_REQUIRED:
            raise GenerationBufferRecoveryRequiredError("Generation Buffer recovery is required")


def _validate_uuid4(value: str, field_name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a UUIDv4 string")
    try:
        parsed = UUID(value)
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValueError(f"{field_name} must be a valid UUIDv4") from exc
    if parsed.version != 4:
        raise ValueError(f"{field_name} must be a UUIDv4")
    return value


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("failed to write complete file content")
        view = view[written:]


def _fsync_directory(path: Path) -> None:
    if os.name == "nt":
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
