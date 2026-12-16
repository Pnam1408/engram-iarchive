"""SQLite-backed, rebuildable index for a single Generation Buffer.

The journal remains the source of truth. This index is a query-optimized
projection and can be atomically rebuilt from committed journal records.
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Iterable
from uuid import UUID

from .models import BufferRecord


_SCHEMA_VERSION = 1


class GenerationBufferIndexError(Exception):
    """Base error for Generation Buffer index operations."""


class IndexConflictError(GenerationBufferIndexError):
    """Raised when an identity already maps to different record metadata."""


class IndexCorruptedError(GenerationBufferIndexError):
    """Raised when the SQLite index has an incompatible or invalid schema."""


class SQLiteGenerationBufferIndex:
    """Persistent index for records belonging to exactly one Generation.

    ``apply_batch`` is atomic: either every new row is inserted (with exact
    duplicates treated as idempotent) or the transaction is rolled back.
    ``rebuild`` replaces the complete projection in one transaction.

    The class is safe for concurrent threads in one process. Cross-process
    coordination is delegated to the Generation Buffer manager.
    """

    def __init__(self, path: str | Path, generation_id: str) -> None:
        self._path = Path(path)
        self._generation_id = _validate_uuid4(generation_id, "generation_id")
        self._lock = threading.RLock()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._connection = sqlite3.connect(
            self._path,
            timeout=30.0,
            isolation_level=None,
            check_same_thread=False,
        )
        self._connection.row_factory = sqlite3.Row
        with self._lock:
            self._connection.execute("PRAGMA foreign_keys = ON")
            self._connection.execute("PRAGMA busy_timeout = 30000")
            self._connection.execute("PRAGMA journal_mode = WAL")
            self._connection.execute("PRAGMA synchronous = FULL")
            self._initialize_schema()

    @property
    def path(self) -> Path:
        return self._path

    @property
    def generation_id(self) -> str:
        return self._generation_id

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def __enter__(self) -> "SQLiteGenerationBufferIndex":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def get_by_identity(self, object_id: str, chunk_id: str) -> BufferRecord | None:
        """Return the record for a logical chunk identity, if indexed."""
        with self._lock:
            row = self._connection.execute(
                """SELECT * FROM records
                   WHERE generation_id = ? AND object_id = ? AND chunk_id = ?""",
                (self._generation_id, object_id, chunk_id),
            ).fetchone()
            return _row_to_record(row) if row is not None else None

    def get_by_record_id(self, record_id: str) -> BufferRecord | None:
        """Return a record by its stable physical record identifier."""
        _validate_uuid4(record_id, "record_id")
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM records WHERE generation_id = ? AND record_id = ?",
                (self._generation_id, record_id),
            ).fetchone()
            return _row_to_record(row) if row is not None else None

    def list_records(self) -> tuple[BufferRecord, ...]:
        """Return all indexed records in payload order."""
        with self._lock:
            rows = self._connection.execute(
                """SELECT * FROM records
                   WHERE generation_id = ? ORDER BY record_index ASC""",
                (self._generation_id,),
            ).fetchall()
            return tuple(_row_to_record(row) for row in rows)

    def apply_batch(self, records: Iterable[BufferRecord]) -> int:
        """Atomically index a committed journal batch; return inserted count.

        Exact duplicates are accepted as retries. A duplicate identity or
        record_id with different metadata rejects the entire batch.
        This method does not decide whether the batch is committed; callers
        must invoke it only after the journal commit is durable.
        """
        batch = tuple(records)
        _validate_records_for_generation(batch, self._generation_id)
        if not batch:
            raise ValueError("records must not be empty")
        _validate_batch_sequence(batch)

        inserted = 0
        with self._lock:
            connection = self._connection
            connection.execute("BEGIN IMMEDIATE")
            try:
                existing_count = 0
                tail_before = connection.execute(
                    """SELECT record_index, offset, length FROM records
                       WHERE generation_id = ? ORDER BY record_index DESC LIMIT 1""",
                    (self._generation_id,),
                ).fetchone()
                for record in batch:
                    by_identity = connection.execute(
                        """SELECT * FROM records
                           WHERE generation_id = ? AND object_id = ? AND chunk_id = ?""",
                        (self._generation_id, record.object_id, record.chunk_id),
                    ).fetchone()
                    by_record_id = connection.execute(
                        """SELECT * FROM records
                           WHERE generation_id = ? AND record_id = ?""",
                        (self._generation_id, record.record_id),
                    ).fetchone()

                    if by_identity is not None:
                        existing = _row_to_record(by_identity)
                        if existing != record:
                            raise IndexConflictError(
                                "logical chunk identity already maps to different record metadata"
                            )
                        existing_count += 1
                        continue
                    if by_record_id is not None:
                        existing = _row_to_record(by_record_id)
                        if existing != record:
                            raise IndexConflictError(
                                "record_id already maps to different record metadata"
                            )
                        existing_count += 1
                        continue

                    connection.execute(
                        """INSERT INTO records (
                               generation_id, record_id, record_index, object_id,
                               chunk_id, offset, length, record_hash
                           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                        _record_to_values(record),
                    )
                    inserted += 1
                if existing_count and inserted:
                    raise IndexConflictError(
                        "index contains only part of the batch; rebuild it from the journal"
                    )
                if inserted:
                    expected_index = 0 if tail_before is None else int(tail_before["record_index"]) + 1
                    expected_offset = 0 if tail_before is None else int(tail_before["offset"]) + int(tail_before["length"])
                    if batch[0].record_index != expected_index or batch[0].offset != expected_offset:
                        raise IndexConflictError(
                            "batch does not continue the indexed record sequence; rebuild from journal"
                        )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        return inserted

    def rebuild(self, records: Iterable[BufferRecord]) -> int:
        """Atomically replace the index with records from a validated journal.

        Input must already be in contiguous payload order. The method checks
        identity and record-id uniqueness before replacing the current index.
        """
        rebuilt = tuple(records)
        _validate_records_for_generation(rebuilt, self._generation_id)
        _validate_contiguous_records(rebuilt)
        with self._lock:
            connection = self._connection
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute(
                    "DELETE FROM records WHERE generation_id = ?",
                    (self._generation_id,),
                )
                connection.executemany(
                    """INSERT INTO records (
                           generation_id, record_id, record_index, object_id,
                           chunk_id, offset, length, record_hash
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (_record_to_values(record) for record in rebuilt),
                )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        return len(rebuilt)

    def count(self) -> int:
        with self._lock:
            row = self._connection.execute(
                "SELECT COUNT(*) AS count FROM records WHERE generation_id = ?",
                (self._generation_id,),
            ).fetchone()
            return int(row["count"])

    def clear(self) -> None:
        """Remove all projected rows for this Generation."""
        with self._lock:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                self._connection.execute(
                    "DELETE FROM records WHERE generation_id = ?",
                    (self._generation_id,),
                )
                self._connection.execute("COMMIT")
            except Exception:
                self._connection.execute("ROLLBACK")
                raise

    def _initialize_schema(self) -> None:
        connection = self._connection
        connection.execute(
            """CREATE TABLE IF NOT EXISTS index_metadata (
                   key TEXT PRIMARY KEY,
                   value TEXT NOT NULL
               )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS records (
                   generation_id TEXT NOT NULL,
                   record_id TEXT NOT NULL,
                   record_index INTEGER NOT NULL CHECK(record_index >= 0),
                   object_id TEXT NOT NULL,
                   chunk_id TEXT NOT NULL,
                   offset INTEGER NOT NULL CHECK(offset >= 0),
                   length INTEGER NOT NULL CHECK(length > 0),
                   record_hash BLOB NOT NULL CHECK(length(record_hash) = 32),
                   PRIMARY KEY (generation_id, record_id),
                   UNIQUE (generation_id, object_id, chunk_id),
                   UNIQUE (generation_id, record_index),
                   UNIQUE (generation_id, offset)
               )"""
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_records_generation_offset "
            "ON records(generation_id, offset)"
        )
        metadata = dict(connection.execute("SELECT key, value FROM index_metadata"))
        existing_generation = metadata.get("generation_id")
        if existing_generation is not None and existing_generation != self._generation_id:
            raise IndexCorruptedError("SQLite index belongs to another Generation")
        schema_version = metadata.get("schema_version")
        if schema_version is not None and schema_version != str(_SCHEMA_VERSION):
            raise IndexCorruptedError("unsupported SQLite index schema version")
        connection.execute(
            "INSERT OR REPLACE INTO index_metadata(key, value) VALUES('generation_id', ?)",
            (self._generation_id,),
        )
        connection.execute(
            "INSERT OR REPLACE INTO index_metadata(key, value) VALUES('schema_version', ?)",
            (str(_SCHEMA_VERSION),),
        )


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


def _validate_records_for_generation(
    records: tuple[BufferRecord, ...], generation_id: str
) -> None:
    if any(not isinstance(record, BufferRecord) for record in records):
        raise TypeError("records must contain only BufferRecord values")
    if any(record.generation_id != generation_id for record in records):
        raise ValueError("record belongs to another Generation")


def _validate_contiguous_records(records: tuple[BufferRecord, ...]) -> None:
    identities: set[tuple[str, str]] = set()
    record_ids: set[str] = set()
    expected_offset = 0
    for expected_index, record in enumerate(records):
        if record.record_index != expected_index:
            raise ValueError("record indexes must be contiguous from zero")
        if record.offset != expected_offset:
            raise ValueError("record offsets must be contiguous from zero")
        identity = (record.object_id, record.chunk_id)
        if identity in identities or record.record_id in record_ids:
            raise ValueError("records contain duplicate identity or record_id")
        identities.add(identity)
        record_ids.add(record.record_id)
        expected_offset += record.length


def _validate_batch_sequence(records: tuple[BufferRecord, ...]) -> None:
    for previous, current in zip(records, records[1:]):
        if current.record_index != previous.record_index + 1:
            raise ValueError("batch record indexes must be contiguous")
        if current.offset != previous.offset + previous.length:
            raise ValueError("batch record offsets must be contiguous")


def _record_to_values(record: BufferRecord) -> tuple[object, ...]:
    return (
        record.generation_id,
        record.record_id,
        record.record_index,
        record.object_id,
        record.chunk_id,
        record.offset,
        record.length,
        record.record_hash,
    )


def _row_to_record(row: sqlite3.Row) -> BufferRecord:
    return BufferRecord(
        generation_id=row["generation_id"],
        record_id=row["record_id"],
        record_index=row["record_index"],
        object_id=row["object_id"],
        chunk_id=row["chunk_id"],
        offset=row["offset"],
        length=row["length"],
        record_hash=bytes(row["record_hash"]),
    )
