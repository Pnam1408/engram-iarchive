from uuid import UUID

import pytest

from engram.client.models import (
    ClientChunkIndexEntry,
    ClientChunkStatus,
    UpdateRequest,
    UpdateStrategyType,
)
from engram.client.services import (
    ChunkResolutionIntegrityError,
    ChunkResolutionService,
)
from engram.processing.chunking import FixedSizeChunker


def uuid4(value: int) -> str:
    return str(UUID(int=value, version=4))


class FakeClientChunkIndex:
    def __init__(self, entries=()):
        self.entries = {
            (entry.content_hash, entry.plaintext_size): entry for entry in entries
        }
        self.calls = []
        self.writes = []

    def get(self, object_id, content_hash, plaintext_size):
        self.calls.append((object_id, content_hash, plaintext_size))
        return self.entries.get((content_hash, plaintext_size))

    def register_accepted(self, entry):
        self.writes.append(entry)


class FakeApplication:
    def __init__(self, matches=None, error=None):
        self.matches = matches or {}
        self.error = error
        self.calls = []

    def lookup_chunk_dedup(self, object_id, content_hash, plaintext_size):
        self.calls.append((object_id, content_hash, plaintext_size))
        if self.error is not None:
            raise self.error
        return self.matches.get((content_hash, plaintext_size))


class RecordingChunker:
    def __init__(self, delegate):
        self.delegate = delegate
        self.inputs = []

    def chunk(self, data):
        self.inputs.append(data)
        return self.delegate.chunk(data)


def make_entry(
    data,
    chunk_id,
    *,
    object_id="object-1",
    status=ClientChunkStatus.PENDING,
    committed_at=None,
):
    import hashlib

    return ClientChunkIndexEntry(
        object_id=object_id,
        chunk_id=chunk_id,
        content_hash=hashlib.sha256(data).digest(),
        plaintext_size=len(data),
        origin_version_id=uuid4(900),
        status=status,
        created_at=100,
        accepted_at=100,
        committed_at=committed_at,
    )


def make_service(index=None, app=None, *, chunk_size=4, ids=None, now=1234):
    ids = iter(ids or [uuid4(1), uuid4(2), uuid4(3)])
    return ChunkResolutionService(
        FixedSizeChunker(chunk_size),
        index or FakeClientChunkIndex(),
        app or FakeApplication(),
        chunk_id_factory=lambda: next(ids),
        clock_ms=lambda: now,
    )


def test_empty_input_returns_empty_result_without_lookups():
    index = FakeClientChunkIndex()
    app = FakeApplication()
    result = make_service(index, app).resolve(
        UpdateRequest("object-1", b"", UpdateStrategyType.APPEND, 0)
    )
    assert result.occurrences == ()
    assert result.new_chunks == ()
    assert index.calls == []
    assert app.calls == []


@pytest.mark.parametrize(
    ("strategy", "data"),
    [
        (UpdateStrategyType.APPEND, b"append-only-bytes"),
        (UpdateStrategyType.SPARSE_UPDATE, b"complete-new-object"),
    ],
)
def test_strategy_data_is_passed_unchanged_to_chunker(strategy, data):
    chunker = RecordingChunker(FixedSizeChunker(5))
    ids = iter([uuid4(i) for i in range(10, 20)])
    service = ChunkResolutionService(
        chunker,
        FakeClientChunkIndex(),
        FakeApplication(),
        chunk_id_factory=lambda: next(ids),
        clock_ms=lambda: 123,
    )
    service.resolve(UpdateRequest("object-1", data, strategy, 0))
    assert chunker.inputs == [data]


def test_intra_submission_duplicate_creates_one_new_chunk_and_two_occurrences():
    service = make_service(chunk_size=4, ids=[uuid4(1), uuid4(2)])
    result = service.resolve(
        UpdateRequest("object-1", b"ABCDABCD", UpdateStrategyType.APPEND, 0)
    )
    assert len(result.occurrences) == 2
    assert result.occurrences[0].chunk_id == result.occurrences[1].chunk_id
    assert len(result.new_chunks) == 1
    assert result.new_chunks[0].plaintext_chunk.data == b"ABCD"
    assert result.occurrences[1].source_offset == 4


def test_client_index_hit_skips_application_lookup():
    entry = make_entry(
        b"ABCD", uuid4(11), status=ClientChunkStatus.COMMITTED, committed_at=101
    )
    index = FakeClientChunkIndex([entry])
    app = FakeApplication()
    result = make_service(index, app).resolve(
        UpdateRequest("object-1", b"ABCD", UpdateStrategyType.APPEND, 0)
    )
    assert result.occurrences[0].chunk_id == entry.chunk_id
    assert result.new_chunks == ()
    assert len(index.calls) == 1
    assert app.calls == []


def test_application_hit_is_reused_without_new_chunk():
    import hashlib

    key = (hashlib.sha256(b"ABCD").digest(), 4)
    app = FakeApplication({key: uuid4(12)})
    result = make_service(FakeClientChunkIndex(), app).resolve(
        UpdateRequest("object-1", b"ABCD", UpdateStrategyType.APPEND, 0)
    )
    assert result.occurrences[0].chunk_id == uuid4(12)
    assert result.new_chunks == ()
    assert len(app.calls) == 1


def test_miss_creates_logical_chunk_and_new_chunk_with_injected_metadata():
    result = make_service(ids=[uuid4(20)], now=456).resolve(
        UpdateRequest("object-1", b"ABCD", UpdateStrategyType.APPEND, 0)
    )
    item = result.new_chunks[0]
    assert item.chunk_metadata.chunk_id == uuid4(20)
    assert item.chunk_metadata.object_id == "object-1"
    assert item.chunk_metadata.plaintext_size == 4
    assert item.chunk_metadata.created_at == 456
    assert item.plaintext_chunk.data == b"ABCD"


def test_application_error_propagates_and_does_not_create_chunk():
    app = FakeApplication(error=RuntimeError("application unavailable"))
    service = make_service(app=app)
    with pytest.raises(RuntimeError, match="application unavailable"):
        service.resolve(
            UpdateRequest("object-1", b"ABCD", UpdateStrategyType.APPEND, 0)
        )


def test_invalid_local_entry_is_rejected_as_contract_violation():
    entry = make_entry(b"ABCD", uuid4(31), status=ClientChunkStatus.INVALID)
    service = make_service(index=FakeClientChunkIndex([entry]))
    with pytest.raises(ChunkResolutionIntegrityError):
        service.resolve(
            UpdateRequest("object-1", b"ABCD", UpdateStrategyType.APPEND, 0)
        )


def test_resolver_never_mutates_client_chunk_index():
    index = FakeClientChunkIndex()
    make_service(index=index).resolve(
        UpdateRequest("object-1", b"ABCD", UpdateStrategyType.APPEND, 0)
    )
    assert index.writes == []
