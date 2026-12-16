from __future__ import annotations

import hashlib
import json
from pathlib import Path
from uuid import uuid4

import pytest

from engram.infrastructure.generation_buffer.journal import (
    GenerationJournalError,
    JournalConflictError,
    JournalCorruptedError,
    JournalTailNeedsRecoveryError,
    LocalGenerationJournal,
)
from engram.infrastructure.generation_buffer.models import BufferRecord


def _record(
    generation_id: str,
    *,
    index: int,
    offset: int,
    data: bytes,
    object_id: str = "object-a",
) -> BufferRecord:
    return BufferRecord(
        generation_id=generation_id,
        record_id=str(uuid4()),
        record_index=index,
        object_id=object_id,
        chunk_id=str(uuid4()),
        offset=offset,
        length=len(data),
        record_hash=hashlib.sha256(data).digest(),
    )


def test_append_and_scan_one_atomic_batch(tmp_path: Path) -> None:
    generation_id = str(uuid4())
    journal = LocalGenerationJournal(tmp_path / "journal.log", generation_id)
    records = (
        _record(generation_id, index=0, offset=0, data=b"first"),
        _record(generation_id, index=1, offset=5, data=b"second"),
    )

    committed = journal.append_batch_commit(records)
    scan = journal.scan()

    assert committed.records == records
    assert committed.sequence == 0
    assert len(scan.entries) == 1
    assert scan.entries[0] == committed
    assert scan.record_count == 2
    assert scan.payload_size == 11
    assert not scan.has_incomplete_tail


def test_multiple_batches_form_a_hash_chain(tmp_path: Path) -> None:
    generation_id = str(uuid4())
    journal = LocalGenerationJournal(tmp_path / "journal.log", generation_id)
    first = _record(generation_id, index=0, offset=0, data=b"abc")
    second = _record(generation_id, index=1, offset=3, data=b"de")

    first_commit = journal.append_batch_commit((first,))
    second_commit = journal.append_batch_commit((second,))
    scan = journal.scan()

    assert [entry.sequence for entry in scan.entries] == [0, 1]
    assert second_commit.previous_entry_hash == first_commit.entry_hash
    assert scan.record_count == 2
    assert scan.payload_size == 5


def test_rejects_non_contiguous_batch_without_writing(tmp_path: Path) -> None:
    generation_id = str(uuid4())
    journal = LocalGenerationJournal(tmp_path / "journal.log", generation_id)
    invalid = _record(generation_id, index=1, offset=0, data=b"x")

    with pytest.raises(JournalConflictError, match="indexes"):
        journal.append_batch_commit((invalid,))
    assert journal.path.read_bytes() == b""


def test_incomplete_tail_is_detected_and_must_be_recovered(tmp_path: Path) -> None:
    generation_id = str(uuid4())
    journal = LocalGenerationJournal(tmp_path / "journal.log", generation_id)
    record = _record(generation_id, index=0, offset=0, data=b"abc")
    journal.append_batch_commit((record,))
    with journal.path.open("ab") as stream:
        stream.write(b'{"journal_version":')
        stream.flush()

    scan = journal.scan()
    assert scan.has_incomplete_tail
    assert scan.record_count == 1
    assert journal.truncate_incomplete_tail() == len(b'{"journal_version":')
    assert not journal.scan().has_incomplete_tail

    next_record = _record(generation_id, index=1, offset=3, data=b"d")
    journal.append_batch_commit((next_record,))
    assert journal.scan().record_count == 2


def test_append_refuses_incomplete_tail(tmp_path: Path) -> None:
    generation_id = str(uuid4())
    journal = LocalGenerationJournal(tmp_path / "journal.log", generation_id)
    with journal.path.open("ab") as stream:
        stream.write(b"partial")
    record = _record(generation_id, index=0, offset=0, data=b"x")

    with pytest.raises(JournalTailNeedsRecoveryError):
        journal.append_batch_commit((record,))


def test_complete_entry_tampering_is_corruption(tmp_path: Path) -> None:
    generation_id = str(uuid4())
    journal = LocalGenerationJournal(tmp_path / "journal.log", generation_id)
    record = _record(generation_id, index=0, offset=0, data=b"abc")
    journal.append_batch_commit((record,))

    payload = json.loads(journal.path.read_text())
    payload["records"][0]["length"] = 99
    journal.path.write_text(json.dumps(payload, separators=(",", ":")) + "\n")

    with pytest.raises(JournalCorruptedError, match="entry hash"):
        journal.scan()


def test_rejects_wrong_generation(tmp_path: Path) -> None:
    generation_id = str(uuid4())
    journal = LocalGenerationJournal(tmp_path / "journal.log", generation_id)
    record = _record(str(uuid4()), index=0, offset=0, data=b"abc")

    with pytest.raises(JournalConflictError, match="another Generation"):
        journal.append_batch_commit((record,))


def test_rejects_empty_batch(tmp_path: Path) -> None:
    journal = LocalGenerationJournal(tmp_path / "journal.log", str(uuid4()))
    with pytest.raises(ValueError, match="must not be empty"):
        journal.append_batch_commit(())


def test_rejects_duplicate_logical_chunk_inside_batch(tmp_path: Path) -> None:
    generation_id = str(uuid4())
    journal = LocalGenerationJournal(tmp_path / "journal.log", generation_id)
    chunk_id = str(uuid4())
    first = BufferRecord(
        generation_id=generation_id,
        record_id=str(uuid4()),
        record_index=0,
        object_id="object-a",
        chunk_id=chunk_id,
        offset=0,
        length=1,
        record_hash=hashlib.sha256(b"a").digest(),
    )
    second = BufferRecord(
        generation_id=generation_id,
        record_id=str(uuid4()),
        record_index=1,
        object_id="object-a",
        chunk_id=chunk_id,
        offset=1,
        length=1,
        record_hash=hashlib.sha256(b"b").digest(),
    )

    with pytest.raises(JournalConflictError, match="duplicate logical chunk"):
        journal.append_batch_commit((first, second))
    assert journal.path.read_bytes() == b""
