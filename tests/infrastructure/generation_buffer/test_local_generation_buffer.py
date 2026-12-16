from __future__ import annotations

import hashlib
from uuid import uuid4

import pytest

from engram.infrastructure.generation_buffer import (
    GenerationBufferConflictError,
    GenerationBufferCorruptedError,
    GenerationBufferError,
    GenerationBufferRecoveryRequiredError,
    GenerationBufferState,
    LocalGenerationBuffer,
)
from engram.processing.artifacts import EncryptedChunk


def make_chunk(
    *,
    object_id: str = "object-1",
    chunk_id: str | None = None,
    ciphertext: bytes = b"ciphertext",
) -> EncryptedChunk:
    return EncryptedChunk(
        object_id=object_id,
        chunk_id=chunk_id or str(uuid4()),
        algorithm="AES-256-GCM",
        key_id="key-1",
        nonce=b"0123456789ab",
        ciphertext=ciphertext,
        plaintext_size=10,
        plaintext_sha256=hashlib.sha256(b"plaintext").hexdigest(),
        aad_version=2,
    )


def test_append_batch_and_read_payload(tmp_path):
    generation_id = str(uuid4())
    chunks = (make_chunk(), make_chunk(object_id="object-2"))

    with LocalGenerationBuffer(tmp_path, generation_id) as buffer:
        result = buffer.append_batch(chunks)
        assert result.appended_count == 2
        assert result.duplicate_count == 0
        assert len(result.records) == 2

        snapshot = buffer.get_snapshot()
        payload = buffer.read_payload()
        assert snapshot.entry_count == 2
        assert snapshot.payload_size == len(payload.data)
        assert payload.sha256 == snapshot.payload_sha256
        assert [record.record_index for record in payload.records] == [0, 1]
        assert (
            buffer.get_record(chunks[0].object_id, chunks[0].chunk_id)
            == result.records[0]
        )


def test_exact_retry_is_idempotent(tmp_path):
    generation_id = str(uuid4())
    chunk = make_chunk()
    with LocalGenerationBuffer(tmp_path, generation_id) as buffer:
        first = buffer.append_batch((chunk,))
        second = buffer.append_batch((chunk,))
        assert first.records == second.records
        assert second.appended_count == 0
        assert second.duplicate_count == 1
        assert buffer.get_snapshot().entry_count == 1


def test_partially_overlapping_batch_is_rejected(tmp_path):
    generation_id = str(uuid4())
    first = make_chunk()
    second = make_chunk()
    with LocalGenerationBuffer(tmp_path, generation_id) as buffer:
        buffer.append_batch((first,))
        before = buffer.payload_path.read_bytes()
        with pytest.raises(GenerationBufferConflictError):
            buffer.append_batch((first, second))
        assert buffer.payload_path.read_bytes() == before
        assert buffer.get_snapshot().entry_count == 1


def test_conflicting_retry_rejects_whole_batch_before_write(tmp_path):
    generation_id = str(uuid4())
    chunk = make_chunk()
    conflicting = make_chunk(
        object_id=chunk.object_id,
        chunk_id=chunk.chunk_id,
        ciphertext=b"different-ciphertext",
    )
    with LocalGenerationBuffer(tmp_path, generation_id) as buffer:
        buffer.append_batch((chunk,))
        before = buffer.payload_path.read_bytes()
        with pytest.raises(GenerationBufferConflictError):
            buffer.append_batch((make_chunk(), conflicting))
        assert buffer.payload_path.read_bytes() == before
        assert buffer.get_snapshot().entry_count == 1


def test_restart_rebuilds_index_from_journal(tmp_path):
    generation_id = str(uuid4())
    chunk = make_chunk()
    buffer = LocalGenerationBuffer(tmp_path, generation_id)
    result = buffer.append_batch((chunk,))
    buffer.close()

    # Remove the derived projection; the journal reconstructs it on startup.
    index_path = tmp_path / generation_id / "index.sqlite3"
    for suffix in ("", "-wal", "-shm"):
        path = index_path.with_name(index_path.name + suffix)
        if path.exists():
            path.unlink()

    with LocalGenerationBuffer(tmp_path, generation_id) as reopened:
        assert reopened.get_record(chunk.object_id, chunk.chunk_id) == result.records[0]


def test_recovery_truncates_uncommitted_payload_tail(tmp_path):
    generation_id = str(uuid4())
    chunk = make_chunk()
    with LocalGenerationBuffer(tmp_path, generation_id) as buffer:
        buffer.append_batch((chunk,))
        committed_size = buffer.payload_path.stat().st_size
        with buffer.payload_path.open("ab") as stream:
            stream.write(b"orphan-tail")
            stream.flush()
        # Simulate process restart: startup detects payload beyond journal.
        buffer.close()

    with LocalGenerationBuffer(tmp_path, generation_id) as reopened:
        assert reopened.state == GenerationBufferState.RECOVERY_REQUIRED
        removed = reopened.recover()
        assert removed == len(b"orphan-tail")
        assert reopened.payload_path.stat().st_size == committed_size
        assert reopened.state == GenerationBufferState.OPEN
        assert reopened.get_snapshot().entry_count == 1


def test_sealed_buffer_is_immutable_and_state_survives_restart(tmp_path):
    generation_id = str(uuid4())
    with LocalGenerationBuffer(tmp_path, generation_id) as buffer:
        buffer.append_batch((make_chunk(),))
        snapshot = buffer.seal()
        assert snapshot.state == GenerationBufferState.SEALED
        with pytest.raises(GenerationBufferError):
            buffer.append_batch((make_chunk(),))

    with LocalGenerationBuffer(tmp_path, generation_id) as reopened:
        assert reopened.state == GenerationBufferState.SEALED
        with pytest.raises(GenerationBufferError):
            reopened.append_batch((make_chunk(),))


def test_crash_after_payload_fsync_before_journal_commit_recovers_orphan_payload(
    tmp_path, monkeypatch
):
    """A durable payload batch without a journal commit must be discarded."""
    generation_id = str(uuid4())
    chunk = make_chunk()
    buffer = LocalGenerationBuffer(tmp_path, generation_id)

    def fail_before_journal_commit(_records):
        # append_batch() has already appended and fsynced payload.dat.
        raise OSError("simulated crash before journal append")

    monkeypatch.setattr(
        buffer._journal, "append_batch_commit", fail_before_journal_commit
    )

    with pytest.raises(GenerationBufferRecoveryRequiredError):
        buffer.append_batch((chunk,))

    assert buffer.payload_path.stat().st_size > 0
    assert buffer.journal_path.stat().st_size == 0
    buffer.close()

    with LocalGenerationBuffer(tmp_path, generation_id) as reopened:
        assert reopened.state == GenerationBufferState.RECOVERY_REQUIRED
        removed = reopened.recover()
        assert removed > 0
        assert reopened.payload_path.stat().st_size == 0
        assert reopened.get_snapshot().entry_count == 0
        assert reopened.state == GenerationBufferState.OPEN


def test_crash_during_journal_write_discards_incomplete_journal_tail_and_payload(
    tmp_path, monkeypatch
):
    """An unterminated journal line is not a commit and its payload is orphaned."""
    import os

    generation_id = str(uuid4())
    chunk = make_chunk()
    buffer = LocalGenerationBuffer(tmp_path, generation_id)

    def write_partial_journal_then_fail(_records):
        fd = os.open(buffer.journal_path, os.O_WRONLY | os.O_APPEND)
        try:
            os.write(fd, b'{"journal_version":1,"entry_type":"BATCH_COMMIT"')
            os.fsync(fd)
        finally:
            os.close(fd)
        raise OSError("simulated process interruption during journal write")

    monkeypatch.setattr(
        buffer._journal, "append_batch_commit", write_partial_journal_then_fail
    )

    with pytest.raises(GenerationBufferRecoveryRequiredError):
        buffer.append_batch((chunk,))

    assert buffer.journal_path.read_bytes().startswith(b'{"journal_version":1')
    assert not buffer.journal_path.read_bytes().endswith(b"\n")
    buffer.close()

    with LocalGenerationBuffer(tmp_path, generation_id) as reopened:
        assert reopened.state == GenerationBufferState.RECOVERY_REQUIRED
        removed = reopened.recover()
        assert removed > 0
        assert reopened.journal_path.read_bytes() == b""
        assert reopened.payload_path.read_bytes() == b""
        assert reopened.get_snapshot().entry_count == 0


def test_crash_after_journal_commit_before_sqlite_update_rebuilds_index(
    tmp_path, monkeypatch
):
    """A committed journal batch survives even if the SQLite projection is stale."""
    generation_id = str(uuid4())
    chunks = (make_chunk(), make_chunk(object_id="object-2"))
    buffer = LocalGenerationBuffer(tmp_path, generation_id)

    def fail_index_update(_records):
        # Journal commit and fsync have completed before this method is called.
        raise OSError("simulated crash before SQLite transaction")

    monkeypatch.setattr(buffer._index, "apply_batch", fail_index_update)

    with pytest.raises(GenerationBufferRecoveryRequiredError):
        buffer.append_batch(chunks)

    assert buffer.journal_path.stat().st_size > 0
    committed_payload = buffer.payload_path.read_bytes()
    assert committed_payload
    buffer.close()

    with LocalGenerationBuffer(tmp_path, generation_id) as reopened:
        assert reopened.state == GenerationBufferState.RECOVERY_REQUIRED
        assert reopened.recover() == 0
        assert reopened.state == GenerationBufferState.OPEN
        assert len(reopened.iter_records()) == len(chunks)
        assert reopened.get_snapshot().entry_count == len(chunks)
        assert reopened.payload_path.read_bytes() == committed_payload
        for chunk in chunks:
            assert reopened.get_record(chunk.object_id, chunk.chunk_id) is not None


def test_recovery_marks_payload_shorter_than_committed_journal_as_corrupted(tmp_path):
    """Recovery must never silently discard or rewrite committed journal data."""
    generation_id = str(uuid4())
    buffer = LocalGenerationBuffer(tmp_path, generation_id)
    buffer.append_batch((make_chunk(),))
    committed_size = buffer.payload_path.stat().st_size
    buffer.close()

    payload_path = tmp_path / generation_id / "payload.dat"
    with payload_path.open("r+b") as stream:
        stream.truncate(committed_size - 1)

    with LocalGenerationBuffer(tmp_path, generation_id) as reopened:
        assert reopened.state == GenerationBufferState.RECOVERY_REQUIRED
        with pytest.raises(GenerationBufferCorruptedError):
            reopened.recover()
        assert reopened.state == GenerationBufferState.CORRUPTED
