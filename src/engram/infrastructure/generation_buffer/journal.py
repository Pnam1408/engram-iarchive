"""Append-only, hash-chained journal for Generation Buffer commits.

The payload file is written and fsynced before this journal is appended.  A
complete, valid ``BATCH_COMMIT`` line is therefore the durable commit marker
for every record in that batch.  SQLite is intentionally not referenced here.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable
from uuid import UUID, uuid4

from .models import BufferRecord


_JOURNAL_VERSION = 1
_GENESIS_HASH = "0" * 64


class GenerationJournalError(Exception):
    """Base error for Generation Buffer journal operations."""


class JournalCorruptedError(GenerationJournalError):
    """Raised when a complete journal entry fails structural or hash checks."""


class JournalTailNeedsRecoveryError(GenerationJournalError):
    """Raised when an incomplete final line must be repaired before appending."""


class JournalConflictError(GenerationJournalError):
    """Raised when a batch does not continue the committed payload sequence."""


@dataclass(frozen=True, slots=True)
class JournalBatchCommit:
    """One atomic commit marker covering all newly appended records."""

    generation_id: str
    sequence: int
    batch_id: str
    records: tuple[BufferRecord, ...]
    previous_entry_hash: str
    entry_hash: str


@dataclass(frozen=True, slots=True)
class JournalScanResult:
    """Validated commits and the byte boundary of the last complete entry."""

    entries: tuple[JournalBatchCommit, ...]
    valid_size: int
    has_incomplete_tail: bool

    @property
    def record_count(self) -> int:
        return sum(len(entry.records) for entry in self.entries)

    @property
    def payload_size(self) -> int:
        if not self.entries or not self.entries[-1].records:
            return 0
        last = self.entries[-1].records[-1]
        return last.offset + last.length


class LocalGenerationJournal:
    """Filesystem-backed append-only journal for one Generation.

    The journal uses canonical JSON Lines.  Each complete line contains one
    batch commit and participates in a SHA-256 hash chain.  An unterminated
    final line is treated as an interrupted append; malformed complete lines
    are treated as corruption and are never silently discarded.

    This class is process-thread safe.  Cross-process serialization is the
    responsibility of the Generation Buffer coordinator/manager.
    """

    def __init__(self, path: str | Path, generation_id: str) -> None:
        self._path = Path(path)
        self._generation_id = _validate_uuid4(generation_id, "generation_id")
        self._lock = threading.RLock()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.touch(exist_ok=True)

    @property
    def path(self) -> Path:
        return self._path

    @property
    def generation_id(self) -> str:
        return self._generation_id

    def scan(self) -> JournalScanResult:
        """Read and validate all complete entries without modifying the file."""
        with self._lock:
            raw = self._path.read_bytes()
            entries: list[JournalBatchCommit] = []
            valid_size = 0
            previous_hash = _GENESIS_HASH
            expected_sequence = 0
            expected_record_index = 0
            expected_offset = 0
            identities: set[tuple[str, str]] = set()
            record_ids: set[str] = set()

            lines = raw.splitlines(keepends=True)
            for line_number, line in enumerate(lines, start=1):
                is_complete = line.endswith(b"\n")
                if not is_complete:
                    # Only a final unterminated line is recoverable.
                    if line_number != len(lines):
                        raise JournalCorruptedError("incomplete journal line before end of file")
                    return JournalScanResult(tuple(entries), valid_size, True)
                content = line[:-1]
                if not content:
                    raise JournalCorruptedError(f"empty journal line at line {line_number}")
                try:
                    payload = json.loads(content)
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise JournalCorruptedError(
                        f"invalid JSON in complete journal line {line_number}"
                    ) from exc

                entry = self._decode_entry(payload, line_number)
                if entry.generation_id != self._generation_id:
                    raise JournalCorruptedError("journal entry belongs to another Generation")
                if entry.sequence != expected_sequence:
                    raise JournalCorruptedError("journal sequence is not contiguous")
                if entry.previous_entry_hash != previous_hash:
                    raise JournalCorruptedError("journal hash chain is broken")
                for record in entry.records:
                    if record.record_index != expected_record_index:
                        raise JournalCorruptedError("record indexes are not contiguous")
                    if record.offset != expected_offset:
                        raise JournalCorruptedError("record offsets are not contiguous")
                    identity = (record.object_id, record.chunk_id)
                    if identity in identities:
                        raise JournalCorruptedError("duplicate logical chunk in journal")
                    if record.record_id in record_ids:
                        raise JournalCorruptedError("duplicate record_id in journal")
                    identities.add(identity)
                    record_ids.add(record.record_id)
                    expected_record_index += 1
                    expected_offset += record.length

                hash_payload = dict(payload)
                hash_payload.pop("entry_hash", None)
                expected_hash = _calculate_entry_hash(hash_payload)
                if entry.entry_hash != expected_hash:
                    raise JournalCorruptedError("journal entry hash does not match content")

                entries.append(entry)
                previous_hash = entry.entry_hash
                expected_sequence += 1
                valid_size += len(line)

            return JournalScanResult(tuple(entries), valid_size, False)

    def append_batch_commit(self, records: Iterable[BufferRecord]) -> JournalBatchCommit:
        """Durably append one commit entry for a complete, already-fsynced batch.

        The caller must append and fsync the corresponding payload bytes first.
        This method only writes the commit marker; it does not modify payload
        data or the SQLite index.
        """
        batch_records = tuple(records)
        if not batch_records:
            raise ValueError("records must not be empty")
        if any(not isinstance(record, BufferRecord) for record in batch_records):
            raise TypeError("records must contain only BufferRecord values")

        with self._lock:
            scan = self.scan()
            if scan.has_incomplete_tail:
                raise JournalTailNeedsRecoveryError(
                    "journal has an incomplete tail; recover it before appending"
                )
            expected_index = scan.record_count
            expected_offset = scan.payload_size
            existing_identities = {
                (record.object_id, record.chunk_id)
                for entry in scan.entries
                for record in entry.records
            }
            existing_record_ids = {
                record.record_id
                for entry in scan.entries
                for record in entry.records
            }
            batch_identities: set[tuple[str, str]] = set()
            batch_record_ids: set[str] = set()
            for record in batch_records:
                if record.generation_id != self._generation_id:
                    raise JournalConflictError("record belongs to another Generation")
                if record.record_index != expected_index:
                    raise JournalConflictError("batch record indexes do not continue the journal")
                if record.offset != expected_offset:
                    raise JournalConflictError("batch record offsets do not continue the journal")
                identity = (record.object_id, record.chunk_id)
                if identity in existing_identities or identity in batch_identities:
                    raise JournalConflictError("batch contains a duplicate logical chunk")
                if record.record_id in existing_record_ids or record.record_id in batch_record_ids:
                    raise JournalConflictError("batch contains a duplicate record_id")
                batch_identities.add(identity)
                batch_record_ids.add(record.record_id)
                expected_index += 1
                expected_offset += record.length

            previous_hash = scan.entries[-1].entry_hash if scan.entries else _GENESIS_HASH
            sequence = len(scan.entries)
            batch_id = str(uuid4())
            payload = {
                "journal_version": _JOURNAL_VERSION,
                "entry_type": "BATCH_COMMIT",
                "generation_id": self._generation_id,
                "sequence": sequence,
                "batch_id": batch_id,
                "previous_entry_hash": previous_hash,
                "records": [_record_to_dict(record) for record in batch_records],
            }
            entry_hash = _calculate_entry_hash(payload)
            serialized = dict(payload)
            serialized["entry_hash"] = entry_hash
            line = _canonical_json(serialized) + b"\n"

            fd = os.open(self._path, os.O_WRONLY | os.O_APPEND)
            try:
                _write_all(fd, line)
                os.fsync(fd)
            finally:
                os.close(fd)

            return JournalBatchCommit(
                generation_id=self._generation_id,
                sequence=sequence,
                batch_id=batch_id,
                records=batch_records,
                previous_entry_hash=previous_hash,
                entry_hash=entry_hash,
            )

    def truncate_incomplete_tail(self) -> int:
        """Remove only an unterminated final line; return bytes removed.

        Complete but invalid lines are never truncated.  The caller should
        truncate the payload file to ``scan().payload_size`` as part of the
        same recovery procedure before allowing new appends.
        """
        with self._lock:
            scan = self.scan()
            if not scan.has_incomplete_tail:
                return 0
            size = self._path.stat().st_size
            removed = size - scan.valid_size
            with self._path.open("r+b") as stream:
                stream.truncate(scan.valid_size)
                stream.flush()
                os.fsync(stream.fileno())
            return removed

    def _decode_entry(self, payload: object, line_number: int) -> JournalBatchCommit:
        if not isinstance(payload, dict):
            raise JournalCorruptedError(f"journal line {line_number} must contain an object")
        required = {
            "journal_version", "entry_type", "generation_id", "sequence",
            "batch_id", "previous_entry_hash", "records", "entry_hash",
        }
        if set(payload) != required:
            raise JournalCorruptedError(f"journal line {line_number} has unexpected fields")
        if payload["journal_version"] != _JOURNAL_VERSION:
            raise JournalCorruptedError("unsupported journal version")
        if payload["entry_type"] != "BATCH_COMMIT":
            raise JournalCorruptedError("unsupported journal entry type")
        try:
            generation_id = _validate_uuid4(payload["generation_id"], "generation_id")
            batch_id = _validate_uuid4(payload["batch_id"], "batch_id")
            sequence = payload["sequence"]
            if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 0:
                raise ValueError("sequence must be a non-negative integer")
            previous_hash = _validate_hex_digest(payload["previous_entry_hash"], "previous_entry_hash")
            entry_hash = _validate_hex_digest(payload["entry_hash"], "entry_hash")
            raw_records = payload["records"]
            if not isinstance(raw_records, list) or not raw_records:
                raise ValueError("records must be a non-empty list")
            records = tuple(_record_from_dict(item) for item in raw_records)
        except (TypeError, ValueError, KeyError) as exc:
            raise JournalCorruptedError(f"invalid journal line {line_number}: {exc}") from exc
        return JournalBatchCommit(
            generation_id=generation_id,
            sequence=sequence,
            batch_id=batch_id,
            records=records,
            previous_entry_hash=previous_hash,
            entry_hash=entry_hash,
        )


def _record_to_dict(record: BufferRecord) -> dict[str, object]:
    return {
        "generation_id": record.generation_id,
        "record_id": record.record_id,
        "record_index": record.record_index,
        "object_id": record.object_id,
        "chunk_id": record.chunk_id,
        "offset": record.offset,
        "length": record.length,
        "record_hash": record.record_hash.hex(),
    }


def _record_from_dict(payload: object) -> BufferRecord:
    if not isinstance(payload, dict):
        raise ValueError("record entry must be an object")
    required = {
        "generation_id", "record_id", "record_index", "object_id", "chunk_id",
        "offset", "length", "record_hash",
    }
    if set(payload) != required:
        raise ValueError("record entry has unexpected fields")
    if not isinstance(payload["record_hash"], str):
        raise ValueError("record_hash must be a hexadecimal string")
    return BufferRecord(
        generation_id=payload["generation_id"],
        record_id=payload["record_id"],
        record_index=payload["record_index"],
        object_id=payload["object_id"],
        chunk_id=payload["chunk_id"],
        offset=payload["offset"],
        length=payload["length"],
        record_hash=bytes.fromhex(payload["record_hash"]),
    )


def _calculate_entry_hash(payload: dict[str, object]) -> str:
    return hashlib.sha256(_canonical_json(payload)).hexdigest()


def _canonical_json(payload: dict[str, object]) -> bytes:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def _validate_uuid4(value: object, field_name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a UUIDv4 string")
    try:
        parsed = UUID(value)
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValueError(f"{field_name} must be a valid UUIDv4") from exc
    if parsed.version != 4:
        raise ValueError(f"{field_name} must be a UUIDv4")
    return value


def _validate_hex_digest(value: object, field_name: str) -> str:
    if (
        not isinstance(value, str)
        or len(value) != 64
        or any(char not in "0123456789abcdef" for char in value)
    ):
        raise ValueError(f"{field_name} must be a lowercase SHA-256 hex digest")
    return value


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("failed to write complete journal entry")
        view = view[written:]
