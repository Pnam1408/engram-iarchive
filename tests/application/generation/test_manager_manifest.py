from types import SimpleNamespace
from uuid import uuid4

import pytest

from engram.application.generation.manager import (
    GenerationBufferIntegrityError,
    GenerationManager,
)
from engram.commitment.generation import GenerationCommitmentService
from engram.metadata.physical.models import Generation, GenerationStatus


def _generation():
    now = 1_700_000_000_000
    return Generation(
        generation_id=str(uuid4()),
        data_shards=4,
        total_shards=6,
        status=GenerationStatus.OPEN,
        created_at=now,
        updated_at=now,
    )


def _record(generation_id, *, index=0, offset=0):
    return SimpleNamespace(
        generation_id=generation_id,
        record_id=str(uuid4()),
        record_index=index,
        object_id="object-A",
        chunk_id=str(uuid4()),
        offset=offset,
        length=128,
        record_hash=b"r" * 32,
    )


def _manager_for_pure_methods():
    manager = object.__new__(GenerationManager)
    manager._commitments = GenerationCommitmentService()
    manager._clock = lambda: 1_700_000_000_100
    return manager


def test_build_entries_preserves_buffer_order_and_fields():
    generation = _generation()
    first = _record(generation.generation_id, index=0, offset=0)
    second = _record(generation.generation_id, index=1, offset=128)

    entries = GenerationManager._build_entries(generation, (first, second))

    assert len(entries) == 2
    assert entries[0].record_id == first.record_id
    assert entries[0].offset == 0
    assert entries[1].record_id == second.record_id
    assert entries[1].offset == 128


def test_build_entries_rejects_record_from_another_generation():
    generation = _generation()
    record = _record(str(uuid4()))

    with pytest.raises(GenerationBufferIntegrityError):
        GenerationManager._build_entries(generation, (record,))


def test_validate_snapshot_rejects_open_buffer():
    generation = _generation()
    snapshot = SimpleNamespace(
        generation_id=generation.generation_id,
        state="OPEN",
        entry_count=1,
        payload_size=128,
        records=(_record(generation.generation_id),),
    )

    with pytest.raises(GenerationBufferIntegrityError):
        GenerationManager._validate_snapshot(generation, snapshot)


def test_build_bundle_computes_canonical_manifest_root():
    generation = _generation()
    record = _record(generation.generation_id)
    entries = GenerationManager._build_entries(generation, (record,))
    snapshot = SimpleNamespace(payload_size=128)
    manager = _manager_for_pure_methods()

    bundle = manager._build_bundle(generation, snapshot, entries)

    assert bundle.manifest.entry_count == 1
    assert bundle.manifest.payload_size == 128
    assert manager._commitments.verify_manifest(
        generation=generation,
        manifest=bundle.manifest,
        entries=bundle.entries,
    )
