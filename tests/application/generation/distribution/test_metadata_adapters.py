from uuid import uuid4

import pytest

from engram.application.generation.distribution.adapters import (
    GenerationDistributionStateError,
    MetadataGenerationDistributionLifecycle,
    MetadataShardPlacementWriter,
    PlacementConflictError,
    PlacementStateError,
)
from engram.metadata.physical.services.shard_placement import (
    ShardPlacementPreconditionError,
    ShardPlacementIntegrityError,
)
from engram.metadata.database import MetadataDB
from engram.metadata.physical.models import (
    Generation,
    GenerationManifest,
    GenerationShard,
    GenerationStatus,
    PlacementStatus,
    ReceiptType,
    ShardPlacement,
    StorageReceipt,
)
from engram.metadata.physical.repositories import (
    GenerationManifestEntryRepository,
    GenerationManifestRepository,
    GenerationRepository,
    GenerationShardRepository,
    ShardPlacementRepository,
    StorageReceiptRepository,
)
from engram.metadata.physical.services import (
    GenerationLifecycleService,
    ShardPlacementService,
    StorageReceiptService,
)


@pytest.fixture
def db(tmp_path):
    database = MetadataDB(tmp_path / "metadata.db")
    try:
        yield database
    finally:
        database.close()


def make_services(db):
    generations = GenerationRepository(db)
    manifests = GenerationManifestRepository(db)
    manifest_entries = GenerationManifestEntryRepository(db)
    shards = GenerationShardRepository(db)
    placements = ShardPlacementRepository(db)
    receipts = StorageReceiptRepository(db)

    receipt_service = StorageReceiptService(placements, shards, receipts)
    placement_service = ShardPlacementService(
        generations, shards, placements, receipt_service,
        clock=lambda: 100,
    )
    lifecycle = GenerationLifecycleService(
        generations, manifests, manifest_entries, shards,
        clock=lambda: 100,
    )
    return {
        "generations": generations,
        "manifests": manifests,
        "shards": shards,
        "placements": placements,
        "receipts": receipts,
        "receipt_service": receipt_service,
        "placement_service": placement_service,
        "lifecycle": lifecycle,
    }


def put_generation(db, services, *, status=GenerationStatus.STORING):
    generation_id = str(uuid4())
    generation = Generation(
        generation_id=generation_id,
        data_shards=1,
        total_shards=1,
        status=status,
        created_at=1,
        updated_at=10 if status is not GenerationStatus.OPEN else 1,
        sealed_at=None if status is GenerationStatus.OPEN else 5,
        encoded_at=None if status is GenerationStatus.OPEN else 10,
    )
    shard = GenerationShard(
        generation_id=generation_id,
        shard_index=0,
        shard_size=128,
        shard_hash=b"s" * 32,
    )
    manifest = GenerationManifest(
        generation_id=generation_id,
        entry_count=1,
        payload_size=128,
        manifest_root=b"m" * 32,
        created_at=5,
    )
    with db.batch() as batch:
        services["generations"].put(generation, batch)
        services["manifests"].put(manifest, batch)
        services["shards"].put(shard, batch)
        batch.commit()
    return generation, shard


def make_placement(generation_id, *, placement_id=None, created_at=20):
    return ShardPlacement(
        placement_id=placement_id or str(uuid4()),
        generation_id=generation_id,
        shard_index=0,
        storage_node_id="node-1",
        storage_locator="generations/test/shards/0",
        status=PlacementStatus.PENDING,
        created_at=created_at,
        updated_at=created_at,
    )


def make_receipt(placement, shard, receipt_type, *, receipt_id=None, issued_at=30,
                 receipt_data=b"signed-receipt", shard_hash=None):
    return StorageReceipt(
        receipt_id=receipt_id or str(uuid4()),
        placement_id=placement.placement_id,
        generation_id=placement.generation_id,
        shard_index=placement.shard_index,
        storage_node_id=placement.storage_node_id,
        receipt_type=receipt_type,
        shard_hash=shard_hash if shard_hash is not None else shard.shard_hash,
        stored_size=shard.shard_size,
        issued_at=issued_at,
        receipt_data=receipt_data,
    )


def test_register_pending_persists_and_is_idempotent(db):
    services = make_services(db)
    generation, _ = put_generation(db, services)
    adapter = MetadataShardPlacementWriter(
        database=db,
        placement_service=services["placement_service"],
        receipt_service=services["receipt_service"],
    )
    placement = make_placement(generation.generation_id)

    assert adapter.register_pending(placement) == placement
    assert services["placements"].get(placement.placement_id) == placement
    assert adapter.register_pending(placement) == placement


def test_register_pending_rejects_conflicting_retry(db):
    services = make_services(db)
    generation, _ = put_generation(db, services)
    adapter = MetadataShardPlacementWriter(
        database=db,
        placement_service=services["placement_service"],
        receipt_service=services["receipt_service"],
    )
    placement = make_placement(generation.generation_id)
    adapter.register_pending(placement)

    conflicting = ShardPlacement(
        placement_id=placement.placement_id,
        generation_id=placement.generation_id,
        shard_index=placement.shard_index,
        storage_node_id="different-node",
        storage_locator=placement.storage_locator,
        status=PlacementStatus.PENDING,
        created_at=placement.created_at,
        updated_at=placement.updated_at,
    )
    with pytest.raises(PlacementConflictError):
        adapter.register_pending(conflicting)


def test_register_pending_does_not_persist_when_generation_is_not_storing(db):
    services = make_services(db)
    generation, _ = put_generation(db, services, status=GenerationStatus.ENCODED)
    adapter = MetadataShardPlacementWriter(
        database=db,
        placement_service=services["placement_service"],
        receipt_service=services["receipt_service"],
    )
    placement = make_placement(generation.generation_id)

    with pytest.raises(ShardPlacementPreconditionError):
        adapter.register_pending(placement)
    assert services["placements"].get(placement.placement_id) is None


def test_mark_stored_atomically_persists_ack_and_transition(db):
    services = make_services(db)
    generation, shard = put_generation(db, services)
    adapter = MetadataShardPlacementWriter(
        database=db,
        placement_service=services["placement_service"],
        receipt_service=services["receipt_service"],
    )
    placement = make_placement(generation.generation_id)
    adapter.register_pending(placement)
    ack = make_receipt(placement, shard, ReceiptType.STORAGE_ACK)

    stored = adapter.mark_stored(placement, ack)

    assert stored.status is PlacementStatus.STORED
    assert stored.stored_at == ack.issued_at
    assert services["placements"].get(placement.placement_id) == stored
    assert services["receipts"].get(ack.receipt_id) == ack
    assert services["receipt_service"].list_for_placement(placement.placement_id) == (ack,)


def test_mark_stored_is_idempotent_for_same_receipt(db):
    services = make_services(db)
    generation, shard = put_generation(db, services)
    adapter = MetadataShardPlacementWriter(
        database=db,
        placement_service=services["placement_service"],
        receipt_service=services["receipt_service"],
    )
    placement = make_placement(generation.generation_id)
    adapter.register_pending(placement)
    ack = make_receipt(placement, shard, ReceiptType.STORAGE_ACK)

    first = adapter.mark_stored(placement, ack)
    second = adapter.mark_stored(placement, ack)

    assert second == first
    assert services["receipts"].list_for_placement(placement.placement_id) == (ack,)


def test_mark_stored_rejects_mismatched_receipt_without_partial_write(db):
    services = make_services(db)
    generation, shard = put_generation(db, services)
    adapter = MetadataShardPlacementWriter(
        database=db,
        placement_service=services["placement_service"],
        receipt_service=services["receipt_service"],
    )
    placement = make_placement(generation.generation_id)
    adapter.register_pending(placement)
    bad_receipt = make_receipt(
        placement, shard, ReceiptType.STORAGE_ACK, shard_hash=b"x" * 32
    )

    with pytest.raises(ShardPlacementIntegrityError):
        adapter.mark_stored(placement, bad_receipt)

    assert services["placements"].get(placement.placement_id).status is PlacementStatus.PENDING
    assert services["receipts"].get(bad_receipt.receipt_id) is None


def test_mark_verified_atomically_persists_verification_and_transition(db):
    services = make_services(db)
    generation, shard = put_generation(db, services)
    adapter = MetadataShardPlacementWriter(
        database=db,
        placement_service=services["placement_service"],
        receipt_service=services["receipt_service"],
    )
    placement = make_placement(generation.generation_id)
    adapter.register_pending(placement)
    ack = make_receipt(placement, shard, ReceiptType.STORAGE_ACK, issued_at=30)
    stored = adapter.mark_stored(placement, ack)
    verification = make_receipt(
        stored, shard, ReceiptType.STORAGE_VERIFICATION, issued_at=40
    )

    verified = adapter.mark_verified(stored, verification)

    assert verified.status is PlacementStatus.VERIFIED
    assert verified.verified_at == verification.issued_at
    assert services["placements"].get(placement.placement_id) == verified
    assert services["receipts"].get(ack.receipt_id) == ack
    assert services["receipts"].get(verification.receipt_id) == verification


def test_mark_verified_requires_stored_placement(db):
    services = make_services(db)
    generation, shard = put_generation(db, services)
    adapter = MetadataShardPlacementWriter(
        database=db,
        placement_service=services["placement_service"],
        receipt_service=services["receipt_service"],
    )
    placement = make_placement(generation.generation_id)
    adapter.register_pending(placement)
    verification = make_receipt(
        placement, shard, ReceiptType.STORAGE_VERIFICATION
    )

    with pytest.raises(PlacementStateError):
        adapter.mark_verified(placement, verification)

    assert services["receipts"].get(verification.receipt_id) is None
    assert services["placements"].get(placement.placement_id).status is PlacementStatus.PENDING


def test_mark_failed_is_idempotent_and_does_not_create_receipt(db):
    services = make_services(db)
    generation, _ = put_generation(db, services)
    adapter = MetadataShardPlacementWriter(
        database=db,
        placement_service=services["placement_service"],
        receipt_service=services["receipt_service"],
    )
    placement = make_placement(generation.generation_id)
    adapter.register_pending(placement)

    failed = adapter.mark_failed(placement)

    assert failed.status is PlacementStatus.FAILED
    assert adapter.mark_failed(placement) == failed
    assert services["receipts"].list_for_placement(placement.placement_id) == ()


def test_start_storing_transitions_encoded_generation(db):
    services = make_services(db)
    generation, _ = put_generation(db, services, status=GenerationStatus.ENCODED)
    adapter = MetadataGenerationDistributionLifecycle(
        database=db,
        lifecycle_service=services["lifecycle"],
    )

    storing = adapter.start_storing(
        generation.generation_id,
        expected_updated_at=generation.updated_at,
    )

    assert storing.status is GenerationStatus.STORING
    assert services["generations"].get(generation.generation_id) == storing


def test_start_storing_is_idempotent_after_restart(db):
    services = make_services(db)
    generation, _ = put_generation(db, services, status=GenerationStatus.STORING)
    adapter = MetadataGenerationDistributionLifecycle(
        database=db,
        lifecycle_service=services["lifecycle"],
    )

    assert adapter.start_storing(
        generation.generation_id,
        expected_updated_at=generation.updated_at,
    ) == generation


def test_start_storing_rejects_stale_timestamp(db):
    services = make_services(db)
    generation, _ = put_generation(db, services, status=GenerationStatus.ENCODED)
    adapter = MetadataGenerationDistributionLifecycle(
        database=db,
        lifecycle_service=services["lifecycle"],
    )

    with pytest.raises(GenerationDistributionStateError):
        adapter.start_storing(generation.generation_id, expected_updated_at=9)

    assert services["generations"].get(generation.generation_id) == generation


def test_start_storing_rejects_invalid_generation_state(db):
    services = make_services(db)
    generation, _ = put_generation(db, services, status=GenerationStatus.OPEN)
    adapter = MetadataGenerationDistributionLifecycle(
        database=db,
        lifecycle_service=services["lifecycle"],
    )

    with pytest.raises(GenerationDistributionStateError):
        adapter.start_storing(
            generation.generation_id,
            expected_updated_at=generation.updated_at,
        )

    assert services["generations"].get(generation.generation_id) == generation


def test_start_storing_rejects_missing_generation(db):
    services = make_services(db)
    adapter = MetadataGenerationDistributionLifecycle(
        database=db,
        lifecycle_service=services["lifecycle"],
    )

    with pytest.raises(GenerationDistributionStateError):
        adapter.start_storing(str(uuid4()), expected_updated_at=1)

def test_mark_stored_rolls_back_receipt_if_placement_update_fails(db, monkeypatch):
    services = make_services(db)
    generation, shard = put_generation(db, services)
    adapter = MetadataShardPlacementWriter(
        database=db,
        placement_service=services["placement_service"],
        receipt_service=services["receipt_service"],
    )
    placement = make_placement(generation.generation_id)
    adapter.register_pending(placement)
    ack = make_receipt(placement, shard, ReceiptType.STORAGE_ACK)

    def fail_update(*args, **kwargs):
        raise RuntimeError("simulated placement write failure")

    monkeypatch.setattr(services["placements"], "update", fail_update)
    with pytest.raises(RuntimeError, match="simulated placement write failure"):
        adapter.mark_stored(placement, ack)

    assert services["placements"].get(placement.placement_id) == placement
    assert services["receipts"].get(ack.receipt_id) is None


def test_mark_verified_rolls_back_receipt_if_placement_update_fails(db, monkeypatch):
    services = make_services(db)
    generation, shard = put_generation(db, services)
    adapter = MetadataShardPlacementWriter(
        database=db,
        placement_service=services["placement_service"],
        receipt_service=services["receipt_service"],
    )
    placement = make_placement(generation.generation_id)
    adapter.register_pending(placement)
    ack = make_receipt(placement, shard, ReceiptType.STORAGE_ACK, issued_at=30)
    stored = adapter.mark_stored(placement, ack)
    verification = make_receipt(
        stored, shard, ReceiptType.STORAGE_VERIFICATION, issued_at=40
    )

    def fail_update(*args, **kwargs):
        raise RuntimeError("simulated placement write failure")

    monkeypatch.setattr(services["placements"], "update", fail_update)
    with pytest.raises(RuntimeError, match="simulated placement write failure"):
        adapter.mark_verified(stored, verification)

    assert services["placements"].get(placement.placement_id) == stored
    assert services["receipts"].get(verification.receipt_id) is None
