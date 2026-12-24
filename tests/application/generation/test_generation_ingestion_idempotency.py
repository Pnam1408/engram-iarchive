from __future__ import annotations

import hashlib
import threading
import uuid
from dataclasses import dataclass
from enum import StrEnum

import pytest

from engram.application.generation.coordinator import (
    GenerationCoordinator,
    GenerationIngestionConflictError,
)
from engram.metadata.physical.models import Generation, GenerationStatus
from engram.metadata.pending.models import (
    IngestionReceiptStatus,
)
from engram.processing.artifacts import EncryptedChunk
from engram.processing.payload.format import encode_record


def uid() -> str:
    return str(uuid.uuid4())


class BufferState(StrEnum):
    OPEN = "OPEN"
    SEALED = "SEALED"


@dataclass(frozen=True)
class FakeRecord:
    object_id: str
    chunk_id: str
    record_id: str
    record_hash: bytes
    length: int


@dataclass(frozen=True)
class FakeAppendResult:
    records: tuple[FakeRecord, ...]
    appended_count: int


class FakeBatch:
    def commit(self):
        return None


class FakeDB:
    def batch(self):
        return FakeBatch()


class FakeBuffer:
    def __init__(self, generation_id: str):
        self.generation_id = generation_id
        self.state = BufferState.OPEN
        self.records: dict[tuple[str, str], FakeRecord] = {}
        self.append_calls = 0

    def append_batch(self, chunks):
        chunks = tuple(chunks)
        self.append_calls += 1
        added = []
        for chunk in chunks:
            key = (chunk.object_id, chunk.chunk_id)
            raw = encode_record(chunk)
            digest = hashlib.sha256(raw).digest()
            current = self.records.get(key)
            if current is not None:
                if current.record_hash != digest or current.length != len(raw):
                    raise ValueError("conflicting record")
                continue
            record = FakeRecord(
                object_id=chunk.object_id,
                chunk_id=chunk.chunk_id,
                record_id=uid(),
                record_hash=digest,
                length=len(raw),
            )
            self.records[key] = record
            added.append(record)
        return FakeAppendResult(tuple(added), len(added))

    def get_record(self, object_id, chunk_id):
        return self.records.get((object_id, chunk_id))

    def seal(self):
        self.state = BufferState.SEALED


class FakeBufferFactory:
    def __init__(self):
        self.buffers: dict[str, FakeBuffer] = {}

    def exists(self, generation_id):
        return generation_id in self.buffers

    def open(self, generation_id):
        return self.buffers.setdefault(generation_id, FakeBuffer(generation_id))


class FakeGenerationRepository:
    def __init__(self):
        self.items: dict[str, Generation] = {}

    def get(self, generation_id):
        return self.items.get(generation_id)

    def list_open(self):
        return tuple(g for g in self.items.values() if g.status is GenerationStatus.OPEN)


class FakeLifecycle:
    def __init__(self, generations):
        self.generations = generations

    def create(self, generation, *, batch):
        self.generations.items[generation.generation_id] = generation

    def seal(self, generation_id, expected_updated_at, *, batch):
        current = self.generations.items[generation_id]
        sealed = Generation(
            generation_id=current.generation_id,
            data_shards=current.data_shards,
            total_shards=current.total_shards,
            status=GenerationStatus.SEALED,
            created_at=current.created_at,
            updated_at=expected_updated_at + 1,
            sealed_at=expected_updated_at + 1,
        )
        self.generations.items[generation_id] = sealed
        return sealed


class FakeReceiptRepository:
    def __init__(self):
        self.items = {}

    def get(self, object_id, version_id):
        return self.items.get((object_id, version_id))

    def put(self, receipt, batch):
        key = (receipt.object_id, receipt.version_id)
        if key in self.items:
            raise AssertionError("duplicate receipt write")
        self.items[key] = receipt

    def update_status(self, object_id, version_id, *, status, accepted_at, batch):
        from dataclasses import replace

        key = (object_id, version_id)
        current = self.items[key]
        updated = replace(
            current,
            status=status,
            accepted_at=accepted_at,
        )
        self.items[key] = updated
        return updated


class FakePlacementRepository:
    def __init__(self):
        self.items = {}
        self.fail_next_put = False

    def get(self, object_id, chunk_id):
        return self.items.get((object_id, chunk_id))

    def put(self, placement, batch):
        if self.fail_next_put:
            self.fail_next_put = False
            raise RuntimeError("simulated crash before placement metadata commit")
        key = (placement.object_id, placement.chunk_id)
        if key in self.items:
            raise AssertionError("duplicate placement")
        self.items[key] = placement


class FakeManifestRepository:
    def get(self, generation_id):
        return None


@dataclass
class Harness:
    coordinator: GenerationCoordinator
    generations: FakeGenerationRepository
    buffers: FakeBufferFactory
    receipts: FakeReceiptRepository
    placements: FakePlacementRepository


@pytest.fixture
def harness():
    generations = FakeGenerationRepository()
    buffers = FakeBufferFactory()
    receipts = FakeReceiptRepository()
    placements = FakePlacementRepository()
    coordinator = GenerationCoordinator(
        database=FakeDB(),
        generation_repository=generations,
        lifecycle_service=FakeLifecycle(generations),
        buffer_factory=buffers,
        data_shards=2,
        total_shards=3,
        manifest_repository=FakeManifestRepository(),
        ingestion_receipt_repository=receipts,
        pending_chunk_placement_repository=placements,
        clock=iter(range(100, 10000)).__next__,
    )
    coordinator.initialize()
    return Harness(coordinator, generations, buffers, receipts, placements)


def make_chunk(object_id: str, chunk_id: str | None = None) -> EncryptedChunk:
    return EncryptedChunk(
        object_id=object_id,
        chunk_id=chunk_id or uid(),
        algorithm="AES-256-GCM",
        key_id="test-key",
        nonce=b"0123456789ab",
        ciphertext=b"encrypted-test-payload",
        plaintext_size=20,
        plaintext_sha256=hashlib.sha256(b"plaintext-test-payload").hexdigest(),
    )


def test_retry_accepted_submission_does_not_append_again(harness):
    object_id, version_id = "object-1", uid()
    chunk = make_chunk(object_id)
    fingerprint = hashlib.sha256(b"submission-v1").digest()

    first = harness.coordinator.accept_submission(
        object_id=object_id,
        version_id=version_id,
        fingerprint=fingerprint,
        chunks=(chunk,),
    )
    buffer = harness.buffers.open(first.generation_id)
    before = len(buffer.records)

    retry = harness.coordinator.accept_submission(
        object_id=object_id,
        version_id=version_id,
        fingerprint=fingerprint,
        chunks=(chunk,),
    )

    assert first.appended_count == 1
    assert retry.already_accepted is True
    assert retry.appended_count == 0
    assert len(buffer.records) == before == 1
    assert buffer.append_calls == 1
    assert harness.receipts.get(object_id, version_id).status is IngestionReceiptStatus.ACCEPTED


def test_shared_chunk_across_versions_is_appended_once(harness):
    object_id = "object-shared"
    version_1, version_2 = uid(), uid()
    chunk_a = make_chunk(object_id)
    chunk_b = make_chunk(object_id)
    chunk_c = make_chunk(object_id)

    first = harness.coordinator.accept_submission(
        object_id=object_id,
        version_id=version_1,
        fingerprint=hashlib.sha256(b"v1").digest(),
        chunks=(chunk_a, chunk_b),
    )
    second = harness.coordinator.accept_submission(
        object_id=object_id,
        version_id=version_2,
        fingerprint=hashlib.sha256(b"v2").digest(),
        chunks=(chunk_a, chunk_c),
    )

    buffer = harness.buffers.open(first.generation_id)
    assert second.generation_id == first.generation_id
    assert first.appended_count == 2
    assert second.appended_count == 1
    assert second.duplicate_count == 1
    assert len(buffer.records) == 3
    assert buffer.append_calls == 2

    placement_a = harness.placements.get(object_id, chunk_a.chunk_id)
    assert placement_a is not None
    assert placement_a.source_version_id == version_1
    assert harness.placements.get(object_id, chunk_c.chunk_id).source_version_id == version_2


def test_prepared_submission_recovers_from_sealed_reserved_buffer(harness):
    object_id, version_id = "object-recovery", uid()
    chunk = make_chunk(object_id)
    fingerprint = hashlib.sha256(b"recoverable-submission").digest()

    # Simulate the crash window: Buffer append committed, but placement metadata
    # did not. The PREPARED receipt remains durable.
    harness.placements.fail_next_put = True
    with pytest.raises(RuntimeError, match="simulated crash"):
        harness.coordinator.accept_submission(
            object_id=object_id,
            version_id=version_id,
            fingerprint=fingerprint,
            chunks=(chunk,),
        )

    receipt = harness.receipts.get(object_id, version_id)
    assert receipt.status is IngestionReceiptStatus.PREPARED
    reserved_generation_id = receipt.generation_id
    assert reserved_generation_id is not None

    reserved_buffer = harness.buffers.open(reserved_generation_id)
    assert len(reserved_buffer.records) == 1
    reserved_buffer.seal()

    # Retry must inspect the reserved (now SEALED) Buffer and reconstruct the
    # placement; it must not create or append to a different Generation.
    result = harness.coordinator.accept_submission(
        object_id=object_id,
        version_id=version_id,
        fingerprint=fingerprint,
        chunks=(chunk,),
    )

    assert result.generation_id == reserved_generation_id
    assert result.appended_count == 0
    assert len(reserved_buffer.records) == 1
    assert reserved_buffer.append_calls == 1
    assert harness.placements.get(object_id, chunk.chunk_id).generation_id == reserved_generation_id
    assert harness.receipts.get(object_id, version_id).status is IngestionReceiptStatus.ACCEPTED


def test_same_version_with_different_fingerprint_is_rejected(harness):
    object_id, version_id = "object-conflict", uid()
    chunk = make_chunk(object_id)

    harness.coordinator.accept_submission(
        object_id=object_id,
        version_id=version_id,
        fingerprint=hashlib.sha256(b"original").digest(),
        chunks=(chunk,),
    )

    with pytest.raises(GenerationIngestionConflictError):
        harness.coordinator.accept_submission(
            object_id=object_id,
            version_id=version_id,
            fingerprint=hashlib.sha256(b"modified").digest(),
            chunks=(chunk,),
        )


def test_concurrent_versions_share_one_chunk_placement(harness):
    object_id = "object-concurrent"
    shared = make_chunk(object_id)
    chunks = (
        (uid(), hashlib.sha256(b"thread-1").digest()),
        (uid(), hashlib.sha256(b"thread-2").digest()),
    )
    barrier = threading.Barrier(2)
    results = []
    errors = []

    def submit(version_id, fingerprint):
        try:
            barrier.wait(timeout=5)
            results.append(
                harness.coordinator.accept_submission(
                    object_id=object_id,
                    version_id=version_id,
                    fingerprint=fingerprint,
                    chunks=(shared,),
                )
            )
        except Exception as exc:  # surfaced in the main test thread
            errors.append(exc)

    threads = [
        threading.Thread(target=submit, args=item)
        for item in chunks
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert not any(thread.is_alive() for thread in threads)
    assert errors == []
    assert len(results) == 2
    assert sum(result.appended_count for result in results) == 1
    assert sum(result.duplicate_count for result in results) == 1

    placement = harness.placements.get(object_id, shared.chunk_id)
    assert placement is not None
    assert len(harness.placements.items) == 1

    generation_id = results[0].generation_id or results[1].generation_id
    buffer = harness.buffers.open(generation_id)
    assert len(buffer.records) == 1
    assert buffer.append_calls == 1
