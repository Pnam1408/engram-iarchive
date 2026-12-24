from __future__ import annotations

import hashlib
import uuid
from dataclasses import replace

import pytest

from engram.application.generation.coordinator import (  # noqa: E402
    CoordinatorState,
    GenerationCoordinator,
    GenerationIngestionConflictError,
)
from engram.infrastructure.generation_buffer.models import (  # noqa: E402
    BufferAppendResult,
    BufferRecord,
    GenerationBufferState,
)
from engram.metadata.physical.models import Generation, GenerationStatus  # noqa: E402
from engram.metadata.pending.models import (  # noqa: E402
    IngestionReceiptStatus,
    PendingChunkPlacement,
    SubmissionIngestionReceipt,
)
from engram.processing.artifacts import EncryptedChunk  # noqa: E402


def uid() -> str:
    return str(uuid.uuid4())


class FakeBatch:
    def __init__(self, db: "FakeDB") -> None:
        self.db = db
        self.operations = []
        self.committed = False

    def stage(self, operation) -> None:
        assert not self.committed
        self.operations.append(operation)

    def commit(self) -> None:
        assert not self.committed
        self.db.commit_count += 1
        if self.db.fail_on_commit == self.db.commit_count:
            raise RuntimeError("simulated metadata commit failure")
        for operation in self.operations:
            operation()
        self.committed = True


class FakeDB:
    def __init__(self) -> None:
        self.commit_count = 0
        self.fail_on_commit: int | None = None

    def batch(self) -> FakeBatch:
        return FakeBatch(self)


class FakeGenerationRepository:
    def __init__(self) -> None:
        self.items: dict[str, Generation] = {}

    def list_open(self) -> tuple[Generation, ...]:
        return tuple(
            item for item in self.items.values()
            if item.status is GenerationStatus.OPEN
        )

    def get(self, generation_id: str) -> Generation | None:
        return self.items.get(generation_id)


class FakeLifecycle:
    def __init__(self, repository: FakeGenerationRepository) -> None:
        self.repository = repository

    def create(self, generation: Generation, *, batch) -> None:
        def apply() -> None:
            if generation.generation_id in self.repository.items:
                raise AssertionError("generation already exists")
            self.repository.items[generation.generation_id] = generation
        batch.stage(apply)

    def seal(self, generation_id: str, expected_updated_at: int, *, batch):
        raise NotImplementedError


class FakeManifestRepository:
    def get(self, generation_id: str):
        return None


class FakeReceiptRepository:
    def __init__(self) -> None:
        self.items: dict[tuple[str, str], SubmissionIngestionReceipt] = {}

    def get(self, object_id: str, version_id: str):
        return self.items.get((object_id, version_id))

    def put(self, receipt: SubmissionIngestionReceipt, batch) -> None:
        key = (receipt.object_id, receipt.version_id)
        existing = self.get(*key)
        if existing is not None:
            raise AssertionError("unexpected duplicate receipt write")
        batch.stage(lambda: self.items.__setitem__(key, receipt))

    def update_status(
        self, object_id: str, version_id: str, *, status, accepted_at, batch
    ):
        current = self.get(object_id, version_id)
        assert current is not None
        assert current.status is IngestionReceiptStatus.PREPARED
        updated = replace(current, status=status, accepted_at=accepted_at)
        batch.stage(
            lambda: self.items.__setitem__((object_id, version_id), updated)
        )
        return updated


class FakePlacementRepository:
    def __init__(self) -> None:
        self.items: dict[tuple[str, str], PendingChunkPlacement] = {}

    def get(self, object_id: str, chunk_id: str):
        return self.items.get((object_id, chunk_id))

    def put(self, placement: PendingChunkPlacement, batch) -> None:
        key = (placement.object_id, placement.chunk_id)
        existing = self.get(*key)
        if existing is not None:
            raise AssertionError("unexpected duplicate placement write")
        batch.stage(lambda: self.items.__setitem__(key, placement))


class FakeBuffer:
    def __init__(self, generation_id: str) -> None:
        self.generation_id = generation_id
        self.state = GenerationBufferState.OPEN
        self.records: dict[tuple[str, str], BufferRecord] = {}
        self.append_calls = 0

    def append_batch(self, chunks):
        chunks = tuple(chunks)
        self.append_calls += 1
        records = []
        appended = 0
        offset = sum(record.length for record in self.records.values())
        for chunk in chunks:
            key = (chunk.object_id, chunk.chunk_id)
            raw = _encode_record_for_fake(chunk)
            digest = hashlib.sha256(raw).digest()
            existing = self.records.get(key)
            if existing is not None:
                if existing.record_hash != digest or existing.length != len(raw):
                    raise ValueError("conflicting record")
                records.append(existing)
                continue
            record = BufferRecord(
                generation_id=self.generation_id,
                record_id=uid(),
                record_index=len(self.records),
                object_id=chunk.object_id,
                chunk_id=chunk.chunk_id,
                offset=offset,
                length=len(raw),
                record_hash=digest,
            )
            self.records[key] = record
            records.append(record)
            offset += len(raw)
            appended += 1
        return BufferAppendResult(
            generation_id=self.generation_id,
            records=tuple(records),
            appended_count=appended,
            duplicate_count=len(chunks) - appended,
        )

    def get_record(self, object_id: str, chunk_id: str):
        return self.records.get((object_id, chunk_id))

    def get_record_by_id(self, record_id: str):
        return next(
            (record for record in self.records.values() if record.record_id == record_id),
            None,
        )

    def iter_records(self):
        return tuple(self.records.values())

    def get_snapshot(self):
        raise NotImplementedError

    def read_payload(self):
        raise NotImplementedError

    def seal(self):
        self.state = GenerationBufferState.SEALED
        return self.get_snapshot()

    def recover(self):
        self.state = GenerationBufferState.OPEN
        return 0


def _encode_record_for_fake(chunk: EncryptedChunk) -> bytes:
    # Keep the fake aligned with the production encoder without importing
    # infrastructure-specific serialization details into the fake Buffer.
    from engram.processing.payload.format import encode_record
    return encode_record(chunk)


class FakeBufferFactory:
    def __init__(self) -> None:
        self.buffers: dict[str, FakeBuffer] = {}

    def exists(self, generation_id: str) -> bool:
        return generation_id in self.buffers

    def open(self, generation_id: str) -> FakeBuffer:
        if generation_id not in self.buffers:
            self.buffers[generation_id] = FakeBuffer(generation_id)
        return self.buffers[generation_id]


def build_harness(*, fail_on_commit: int | None = None):
    db = FakeDB()
    db.fail_on_commit = fail_on_commit
    generations = FakeGenerationRepository()
    lifecycle = FakeLifecycle(generations)
    buffers = FakeBufferFactory()
    receipts = FakeReceiptRepository()
    placements = FakePlacementRepository()
    next_generation_ids = iter([uid(), uid(), uid()])

    def make_coordinator():
        return GenerationCoordinator(
            database=db,
            generation_repository=generations,
            lifecycle_service=lifecycle,
            buffer_factory=buffers,
            data_shards=2,
            total_shards=3,
            manifest_repository=FakeManifestRepository(),
            ingestion_receipt_repository=receipts,
            pending_chunk_placement_repository=placements,
            clock=lambda: 1_000,
            id_factory=lambda: next(next_generation_ids),
        )

    coordinator = make_coordinator()
    coordinator.initialize()
    return coordinator, make_coordinator, db, generations, buffers, receipts, placements


def make_chunk(*, object_id: str, chunk_id: str | None = None, ciphertext=b"ciphertext"):
    return EncryptedChunk(
        object_id=object_id,
        chunk_id=chunk_id or uid(),
        algorithm="AES-256-GCM",
        key_id="test-key",
        nonce=b"0123456789ab",
        ciphertext=ciphertext,
        plaintext_size=12,
        plaintext_sha256=hashlib.sha256(b"plaintext").hexdigest(),
    )


def test_exact_retry_after_accepted_does_not_append_again():
    object_id, version_id = "object-A", uid()
    chunk = make_chunk(object_id=object_id)
    coordinator, _, _, _, buffers, receipts, placements = build_harness()

    first = coordinator.accept_submission(
        object_id=object_id,
        version_id=version_id,
        fingerprint=b"f" * 32,
        chunks=(chunk,),
    )
    buffer = buffers.open(first.generation_id)

    retry = coordinator.accept_submission(
        object_id=object_id,
        version_id=version_id,
        fingerprint=b"f" * 32,
        chunks=(chunk,),
    )

    assert first.appended_count == 1
    assert first.already_accepted is False
    assert retry.already_accepted is True
    assert retry.appended_count == 0
    assert retry.duplicate_count == 1
    assert buffer.append_calls == 1
    assert receipts.get(object_id, version_id).status is IngestionReceiptStatus.ACCEPTED
    assert placements.get(object_id, chunk.chunk_id) is not None


def test_retry_recovers_buffer_append_when_metadata_commit_failed():
    object_id, version_id = "object-A", uid()
    chunk = make_chunk(object_id=object_id)
    coordinator, make_coordinator, db, _, buffers, receipts, placements = build_harness(
        fail_on_commit=3
    )

    # Commit #1 creates the Generation, #2 persists PREPARED, and #3 would
    # persist Placement + ACCEPTED after Buffer append; force #3 to fail.
    with pytest.raises(RuntimeError, match="simulated metadata commit failure"):
        coordinator.accept_submission(
            object_id=object_id,
            version_id=version_id,
            fingerprint=b"r" * 32,
            chunks=(chunk,),
        )

    prepared = receipts.get(object_id, version_id)
    assert prepared is not None
    assert prepared.status is IngestionReceiptStatus.PREPARED
    assert prepared.generation_id is not None
    buffer = buffers.open(prepared.generation_id)
    assert buffer.get_record(object_id, chunk.chunk_id) is not None
    assert placements.get(object_id, chunk.chunk_id) is None
    assert buffer.append_calls == 1

    # Simulate a process restart after the Buffer has been sealed. Metadata
    # still identifies the reserved Generation, so recovery must inspect that
    # exact SEALED Buffer rather than allocating a new OPEN Generation.
    buffer.state = GenerationBufferState.SEALED
    restarted = make_coordinator()
    restarted.initialize()
    assert restarted.state is CoordinatorState.SEAL_PENDING
    recovered = restarted.accept_submission(
        object_id=object_id,
        version_id=version_id,
        fingerprint=b"r" * 32,
        chunks=(chunk,),
    )

    assert recovered.appended_count == 0
    assert recovered.already_accepted is False
    assert recovered.duplicate_count == 1
    assert buffer.append_calls == 1
    assert receipts.get(object_id, version_id).status is IngestionReceiptStatus.ACCEPTED
    assert placements.get(object_id, chunk.chunk_id) is not None
    assert db.commit_count == 4


def test_second_version_reuses_existing_object_scoped_chunk_placement():
    object_id = "object-A"
    chunk = make_chunk(object_id=object_id)
    coordinator, _, _, _, buffers, receipts, placements = build_harness()

    first_version = uid()
    first = coordinator.accept_submission(
        object_id=object_id,
        version_id=first_version,
        fingerprint=b"1" * 32,
        chunks=(chunk,),
    )
    buffer = buffers.open(first.generation_id)
    original_placement = placements.get(object_id, chunk.chunk_id)

    second_version = uid()
    second = coordinator.accept_submission(
        object_id=object_id,
        version_id=second_version,
        fingerprint=b"2" * 32,
        chunks=(chunk,),
    )

    assert second.generation_id is None
    assert second.appended_count == 0
    assert second.duplicate_count == 1
    assert second.already_accepted is False
    assert buffer.append_calls == 1
    assert placements.get(object_id, chunk.chunk_id) == original_placement
    assert receipts.get(object_id, second_version).status is IngestionReceiptStatus.ACCEPTED


def test_same_version_with_different_submission_fingerprint_is_rejected():
    object_id, version_id = "object-A", uid()
    chunk = make_chunk(object_id=object_id)
    coordinator, _, _, _, buffers, _, _ = build_harness()
    first = coordinator.accept_submission(
        object_id=object_id,
        version_id=version_id,
        fingerprint=b"a" * 32,
        chunks=(chunk,),
    )
    buffer = buffers.open(first.generation_id)

    with pytest.raises(GenerationIngestionConflictError):
        coordinator.accept_submission(
            object_id=object_id,
            version_id=version_id,
            fingerprint=b"b" * 32,
            chunks=(chunk,),
        )

    assert buffer.append_calls == 1


def test_existing_placement_with_different_record_content_is_rejected():
    object_id = "object-A"
    chunk = make_chunk(object_id=object_id)
    coordinator, _, _, _, buffers, _, _ = build_harness()
    first = coordinator.accept_submission(
        object_id=object_id,
        version_id=uid(),
        fingerprint=b"x" * 32,
        chunks=(chunk,),
    )
    buffer = buffers.open(first.generation_id)
    changed = replace(chunk, ciphertext=b"different-ciphertext")

    with pytest.raises(GenerationIngestionConflictError):
        coordinator.accept_submission(
            object_id=object_id,
            version_id=uid(),
            fingerprint=b"y" * 32,
            chunks=(changed,),
        )

    assert buffer.append_calls == 1
