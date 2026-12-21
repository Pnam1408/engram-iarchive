from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest
from uuid import uuid4

from engram.challenge.models import (
    NodeCommitmentContext,
    StorageChallenge,
    StorageChallengeEnvelope,
)
from engram.application.generation.distribution import (
    ShardDistributionError,
    ShardDistributionService,
)
from engram.application.generation.distribution.models import DistributionAttemptStatus
from engram.metadata.physical.models import (
    Generation,
    GenerationShard,
    GenerationStatus,
    PlacementStatus,
    ShardPlacement,
)
from engram.processing.storage.nodes.models import NodeIdentity


class FakeNode:
    def __init__(self, node_id: str):
        self.identity = NodeIdentity(node_id)
        self.stored = []
        self.proved = []

    def store_shard(self, request):
        self.stored.append(request)
        return SimpleNamespace(ack=True)

    def prove_storage(self, envelope):
        self.proved.append(envelope)
        return SimpleNamespace(proof=True)


class FakeGenerationReader:
    def __init__(self, generation, shards):
        self.generation = generation
        self.shards = tuple(shards)

    def get_generation(self, generation_id):
        return self.generation if self.generation.generation_id == generation_id else None

    def get_shard(self, generation_id, shard_index):
        return next((s for s in self.shards if s.shard_index == shard_index), None)

    def list_shards(self, generation_id):
        return self.shards


class FakeLifecycle:
    def __init__(self, generation):
        self.generation = generation
        self.calls = []

    def start_storing(self, generation_id, expected_updated_at):
        self.calls.append((generation_id, expected_updated_at))
        self.generation = replace(self.generation, status=GenerationStatus.STORING)
        return self.generation


class FakeShardReader:
    def __init__(self, payloads):
        self.payloads = payloads

    def read_shard(self, generation_id, shard_index):
        return self.payloads[shard_index]


class FakeDirectory:
    def __init__(self, nodes):
        self.nodes = list(nodes)
        self.selected = []

    def select_node(self, request):
        self.selected.append(request)
        return next(n for n in self.nodes if n.identity.node_id not in request.excluded_node_ids)

    def get_node(self, node_id):
        return next((n for n in self.nodes if n.identity.node_id == node_id), None)


class FakeChallengeIssuer:
    def issue(self, placement, shard):
        challenge = StorageChallenge(
            challenge_id=str(uuid4()),
            node_id=placement.storage_node_id,
            generation_id=placement.generation_id,
            global_root="1",
            epoch=1,
            block_id="block-1",
            shard_index=placement.shard_index,
            chunk_index=0,
            issued_at=102,
        )
        context = NodeCommitmentContext(
            generation_id=placement.generation_id,
            global_root=1,
            shard_index=placement.shard_index,
            shard_count=3,
            shard_root=2,
            shard_path=(3, 4),
            protocol="test",
        )
        return StorageChallengeEnvelope(challenge, context)


class FakeVerifier:
    def verify_storage_ack(self, placement, shard, ack):
        return SimpleNamespace(kind="ack", placement_id=placement.placement_id)

    def verify_storage_challenge_response(self, placement, shard, challenge, response):
        return SimpleNamespace(kind="proof", placement_id=placement.placement_id)


class FakePlacementStore:
    def __init__(self):
        self.items = {}

    def list_for_shard(self, generation_id, shard_index):
        return tuple(
            p for p in self.items.values()
            if p.generation_id == generation_id and p.shard_index == shard_index
        )

    def register_pending(self, placement):
        self.items[placement.placement_id] = placement
        return placement

    def mark_stored(self, placement, receipt):
        updated = replace(
            placement,
            status=PlacementStatus.STORED,
            stored_at=101,
            updated_at=101,
        )
        self.items[placement.placement_id] = updated
        return updated

    def mark_verified(self, placement, receipt):
        updated = replace(
            placement,
            status=PlacementStatus.VERIFIED,
            verified_at=103,
            updated_at=103,
        )
        self.items[placement.placement_id] = updated
        return updated

    def mark_failed(self, placement):
        updated = replace(placement, status=PlacementStatus.FAILED)
        self.items[placement.placement_id] = updated
        return updated


def build_service(*, generation_status=GenerationStatus.ENCODED, payloads=None):
    generation_id = str(uuid4())
    payloads = payloads or (b"shard-zero", b"shard-one", b"shard-two")
    shards = tuple(
        GenerationShard(
            generation_id=generation_id,
            shard_index=index,
            shard_size=len(data),
            shard_hash=__import__("hashlib").sha256(data).digest(),
        )
        for index, data in enumerate(payloads)
    )
    generation = Generation(
        generation_id=generation_id,
        data_shards=2,
        total_shards=3,
        status=generation_status,
        created_at=1,
        updated_at=90,
        sealed_at=10,
        encoded_at=20,
    )
    nodes = [FakeNode(f"node-{index}") for index in range(3)]
    lifecycle = FakeLifecycle(generation)
    placements = FakePlacementStore()
    service = ShardDistributionService(
        generation_reader=FakeGenerationReader(generation, shards),
        shard_reader=FakeShardReader(payloads),
        node_directory=FakeDirectory(nodes),
        challenge_issuer=FakeChallengeIssuer(),
        receipt_verifier=FakeVerifier(),
        placement_reader=placements,
        placement_writer=placements,
        generation_lifecycle=lifecycle,
        clock_ms=lambda: 100,
    )
    return service, lifecycle, placements, nodes, generation_id


def test_distribute_stores_and_verifies_every_shard():
    service, lifecycle, placements, nodes, generation_id = build_service()

    result = service.distribute(generation_id)

    assert lifecycle.calls == [(generation_id, 90)]
    assert result.verified_placements == 3
    assert result.failed_placements == 0
    assert len(placements.items) == 3
    assert all(p.status is PlacementStatus.VERIFIED for p in placements.items.values())
    assert sum(len(node.stored) for node in nodes) == 3
    assert sum(len(node.proved) for node in nodes) == 3


def test_distribute_is_idempotent_for_already_verified_shards():
    service, lifecycle, placements, nodes, generation_id = build_service()
    first = service.distribute(generation_id)
    service._generations.generation = replace(
        service._generations.generation, status=GenerationStatus.STORING
    )
    second = service.distribute(generation_id)

    assert first.verified_placements == 3
    assert second.verified_placements == 3
    assert len(placements.items) == 3
    assert sum(len(node.stored) for node in nodes) == 3
    assert sum(len(node.proved) for node in nodes) == 3
    assert len(lifecycle.calls) == 1


def test_distribute_rejects_corrupted_local_encoded_shard():
    service, _, placements, nodes, generation_id = build_service(
        payloads=(b"corrupted", b"shard-one", b"shard-two")
    )
    # Replace the expected hash so the local reader returns bytes inconsistent
    # with immutable GenerationShard metadata.
    generation_reader = service._generations
    first_shard = generation_reader.shards[0]
    generation_reader.shards = (
        replace(first_shard, shard_hash=b"x" * 32),
        *generation_reader.shards[1:],
    )

    with pytest.raises(ShardDistributionError, match="local encoded shard hash mismatch"):
        service.distribute(generation_id)

    assert not any(node.stored for node in nodes)
    assert not placements.items


def test_distribute_can_retry_a_degraded_generation():
    service, lifecycle, placements, nodes, generation_id = build_service()
    degraded = replace(
        service._generations.generation,
        status=GenerationStatus.DEGRADED,
        completed_at=95,
        updated_at=95,
    )
    service._generations.generation = degraded
    lifecycle.generation = degraded

    result = service.distribute(generation_id)

    assert result.verified_placements == 3
    assert len(placements.items) == 3
    # DEGRADED already entered the distribution lifecycle; retry must not try
    # to perform the ENCODED -> STORING transition a second time.
    assert lifecycle.calls == []
