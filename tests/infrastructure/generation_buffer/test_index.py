from __future__ import annotations

import hashlib
from uuid import uuid4

import pytest

from engram.infrastructure.generation_buffer.index import (
    IndexConflictError,
    IndexCorruptedError,
    SQLiteGenerationBufferIndex,
)
from engram.infrastructure.generation_buffer.models import BufferRecord


def make_record(
    generation_id: str,
    *,
    index: int = 0,
    offset: int = 0,
    object_id: str = "object-1",
    chunk_id: str | None = None,
    record_id: str | None = None,
    payload: bytes = b"record",
) -> BufferRecord:
    return BufferRecord(
        generation_id=generation_id,
        record_id=record_id or str(uuid4()),
        record_index=index,
        object_id=object_id,
        chunk_id=chunk_id or str(uuid4()),
        offset=offset,
        length=len(payload),
        record_hash=hashlib.sha256(payload).digest(),
    )


def test_apply_batch_and_query_records(tmp_path) -> None:
    generation_id = str(uuid4())
    first = make_record(generation_id, index=0, offset=0, payload=b"one")
    second = make_record(generation_id, index=1, offset=3, payload=b"two")

    with SQLiteGenerationBufferIndex(tmp_path / "index.db", generation_id) as index:
        assert index.apply_batch((first, second)) == 2
        assert index.count() == 2
        assert index.get_by_identity(first.object_id, first.chunk_id) == first
        assert index.get_by_record_id(second.record_id) == second
        assert index.list_records() == (first, second)


def test_exact_duplicate_batch_is_idempotent(tmp_path) -> None:
    generation_id = str(uuid4())
    record = make_record(generation_id)
    with SQLiteGenerationBufferIndex(tmp_path / "index.db", generation_id) as index:
        assert index.apply_batch((record,)) == 1
        assert index.apply_batch((record,)) == 0
        assert index.list_records() == (record,)


def test_conflicting_identity_rolls_back_entire_batch(tmp_path) -> None:
    generation_id = str(uuid4())
    existing = make_record(generation_id)
    new_record = make_record(
        generation_id,
        index=1,
        offset=existing.length,
        payload=b"new",
    )
    conflict = make_record(
        generation_id,
        index=2,
        offset=existing.length + new_record.length,
        object_id=existing.object_id,
        chunk_id=existing.chunk_id,
        payload=b"different",
    )

    with SQLiteGenerationBufferIndex(tmp_path / "index.db", generation_id) as index:
        index.apply_batch((existing,))
        with pytest.raises(IndexConflictError):
            index.apply_batch((new_record, conflict))
        assert index.list_records() == (existing,)


def test_rebuild_replaces_index_atomically(tmp_path) -> None:
    generation_id = str(uuid4())
    old = make_record(generation_id)
    first = make_record(generation_id, index=0, offset=0, payload=b"a")
    second = make_record(generation_id, index=1, offset=1, payload=b"bc")

    with SQLiteGenerationBufferIndex(tmp_path / "index.db", generation_id) as index:
        index.apply_batch((old,))
        assert index.rebuild((first, second)) == 2
        assert index.list_records() == (first, second)


def test_rebuild_rejects_non_contiguous_records_without_destroying_old_index(tmp_path) -> None:
    generation_id = str(uuid4())
    old = make_record(generation_id)
    invalid = make_record(generation_id, index=2, offset=10)

    with SQLiteGenerationBufferIndex(tmp_path / "index.db", generation_id) as index:
        index.apply_batch((old,))
        with pytest.raises(ValueError, match="contiguous"):
            index.rebuild((invalid,))
        assert index.list_records() == (old,)


def test_index_is_persistent_across_reopen(tmp_path) -> None:
    generation_id = str(uuid4())
    record = make_record(generation_id)
    path = tmp_path / "index.db"

    with SQLiteGenerationBufferIndex(path, generation_id) as index:
        index.apply_batch((record,))

    with SQLiteGenerationBufferIndex(path, generation_id) as reopened:
        assert reopened.get_by_record_id(record.record_id) == record


def test_database_is_bound_to_one_generation(tmp_path) -> None:
    path = tmp_path / "index.db"
    with SQLiteGenerationBufferIndex(path, str(uuid4())):
        pass

    with pytest.raises(IndexCorruptedError, match="another Generation"):
        SQLiteGenerationBufferIndex(path, str(uuid4()))


def test_empty_batch_is_rejected(tmp_path) -> None:
    with SQLiteGenerationBufferIndex(tmp_path / "index.db", str(uuid4())) as index:
        with pytest.raises(ValueError, match="not be empty"):
            index.apply_batch(())


def test_duplicate_record_index_rejected_without_partial_insert(tmp_path) -> None:
    generation_id = str(uuid4())
    first = make_record(generation_id)
    second = make_record(
        generation_id,
        index=0,
        offset=first.length,
        payload=b"other",
    )
    with SQLiteGenerationBufferIndex(tmp_path / "index.db", generation_id) as index:
        with pytest.raises(ValueError, match="contiguous"):
            index.apply_batch((first, second))
        assert index.count() == 0
