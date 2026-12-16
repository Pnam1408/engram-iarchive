from __future__ import annotations

import hashlib
from uuid import uuid4

import pytest

from engram.infrastructure.generation_buffer.models import (
    BufferAppendResult,
    BufferRecord,
    BufferSnapshot,
    GenerationBufferState,
)


def _record(*, generation_id: str, index: int, offset: int, object_id: str = "object-a") -> BufferRecord:
    return BufferRecord(
        generation_id=generation_id,
        record_id=str(uuid4()),
        record_index=index,
        object_id=object_id,
        chunk_id=str(uuid4()),
        offset=offset,
        length=10,
        record_hash=hashlib.sha256(f"record-{index}".encode()).digest(),
    )


def test_buffer_record_rejects_non_uuid4_chunk_id() -> None:
    with pytest.raises(ValueError, match="chunk_id must be a valid UUIDv4"):
        BufferRecord(
            generation_id=str(uuid4()),
            record_id=str(uuid4()),
            record_index=0,
            object_id="object-a",
            chunk_id="not-a-uuid",
            offset=0,
            length=10,
            record_hash=hashlib.sha256(b"record").digest(),
        )


def test_snapshot_accepts_empty_open_buffer() -> None:
    snapshot = BufferSnapshot(
        generation_id=str(uuid4()),
        state=GenerationBufferState.OPEN,
        entry_count=0,
        payload_size=0,
        payload_sha256=hashlib.sha256(b"").hexdigest(),
        format_version=2,
        records=(),
    )
    assert snapshot.entry_count == 0


def test_snapshot_requires_contiguous_records() -> None:
    generation_id = str(uuid4())
    records = (
        _record(generation_id=generation_id, index=0, offset=0),
        _record(generation_id=generation_id, index=1, offset=11),
    )
    with pytest.raises(ValueError, match="contiguous"):
        BufferSnapshot(
            generation_id=generation_id,
            state=GenerationBufferState.OPEN,
            entry_count=2,
            payload_size=21,
            payload_sha256=hashlib.sha256(b"x" * 21).hexdigest(),
            format_version=2,
            records=records,
        )


def test_append_result_accounts_for_entire_batch() -> None:
    generation_id = str(uuid4())
    record = _record(generation_id=generation_id, index=0, offset=0)
    result = BufferAppendResult(
        generation_id=generation_id,
        records=(record,),
        appended_count=0,
        duplicate_count=1,
    )
    assert result.duplicate_count == 1

    with pytest.raises(ValueError, match="account for every record"):
        BufferAppendResult(
            generation_id=generation_id,
            records=(record,),
            appended_count=1,
            duplicate_count=1,
        )
