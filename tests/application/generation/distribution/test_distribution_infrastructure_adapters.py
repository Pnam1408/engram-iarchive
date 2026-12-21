from __future__ import annotations

import hashlib
from uuid import uuid4

import pytest

from engram.application.generation.distribution import (
    ChallengeChainContext,
    ChallengeContextStorageChallengeIssuer,
    EncodedShardIntegrityError,
    EncodedShardNotFoundError,
    InMemoryStorageNodeDirectory,
    NoEligibleStorageNodeError,
    StorageBackendEncodedShardReader,
    StorageChallengeIssuanceError,
    StorageNodeRegistrationError,
)
from engram.application.generation.distribution.models import NodeSelectionRequest
from engram.challenge.models import NodeCommitmentContext
from engram.metadata.physical.models import (
    GenerationShard,
    PlacementStatus,
    ShardPlacement,
)
from engram.processing.storage.models import StorageObject
from engram.processing.storage.nodes.models import NodeIdentity
from engram.zk.shard_post.models import ShardPoStCircuitConfig


class MemoryBackend:
    def __init__(self, data=None):
        self.data = dict(data or {})

    def get(self, key):
        if key not in self.data:
            from engram.processing.exceptions import StorageNotFoundError

            raise StorageNotFoundError(key)
        return self.data[key]

    def stat(self, key):
        data = self.get(key)
        return StorageObject(key, len(data), hashlib.sha256(data).hexdigest())


class FakeShardRepository:
    def __init__(self, shards):
        self.shards = {(s.generation_id, s.shard_index): s for s in shards}

    def get(self, generation_id, shard_index):
        return self.shards.get((generation_id, shard_index))


class FakeNode:
    def __init__(self, node_id):
        self.identity = NodeIdentity(node_id)

    def store_shard(self, request):
        raise NotImplementedError

    def read_shard(self, request):
        raise NotImplementedError

    def prove_storage(self, envelope):
        raise NotImplementedError

    def has_shard(self, generation_id, shard_index, storage_locator):
        raise NotImplementedError


def make_stored_placement(*, generation_id=None, shard_index=1, node_id="node-a"):
    now = 100
    return ShardPlacement(
        placement_id=str(uuid4()),
        generation_id=generation_id or str(uuid4()),
        shard_index=shard_index,
        storage_node_id=node_id,
        storage_locator=(
            f"generations/{generation_id}/shards/{shard_index}"
            if generation_id
            else "locator"
        ),
        status=PlacementStatus.STORED,
        created_at=90,
        updated_at=now,
        stored_at=now,
    )


def test_encoded_shard_reader_reads_and_validates_local_artifact():
    generation_id = str(uuid4())
    data = b"encoded-shard-payload"
    shard = GenerationShard(
        generation_id=generation_id,
        shard_index=2,
        shard_size=len(data),
        shard_hash=hashlib.sha256(data).digest(),
    )
    key = f"generations/{generation_id}/shards/2"
    reader = StorageBackendEncodedShardReader(
        backend=MemoryBackend({key: data}),
        shard_repository=FakeShardRepository([shard]),
    )

    assert reader.read_shard(generation_id, 2) == data


def test_encoded_shard_reader_rejects_missing_metadata():
    reader = StorageBackendEncodedShardReader(
        backend=MemoryBackend(), shard_repository=FakeShardRepository([])
    )
    with pytest.raises(EncodedShardNotFoundError):
        reader.read_shard(str(uuid4()), 0)


def test_encoded_shard_reader_rejects_corrupted_bytes():
    generation_id = str(uuid4())
    expected = b"expected-data"
    actual = b"corrupted-data"
    shard = GenerationShard(
        generation_id=generation_id,
        shard_index=0,
        shard_size=len(expected),
        shard_hash=hashlib.sha256(expected).digest(),
    )
    key = f"generations/{generation_id}/shards/0"
    reader = StorageBackendEncodedShardReader(
        backend=MemoryBackend({key: actual}),
        shard_repository=FakeShardRepository([shard]),
    )
    with pytest.raises(EncodedShardIntegrityError):
        reader.read_shard(generation_id, 0)


def test_node_directory_registers_selects_and_resolves_nodes():
    node_b = FakeNode("node-b")
    node_a = FakeNode("node-a")
    directory = InMemoryStorageNodeDirectory([node_b, node_a])

    selected = directory.select_node(NodeSelectionRequest(str(uuid4()), 0, frozenset()))
    assert selected is node_a
    assert directory.get_node("node-b") is node_b
    assert directory.node_ids == ("node-a", "node-b")


def test_node_directory_respects_excluded_nodes():
    node_a = FakeNode("node-a")
    node_b = FakeNode("node-b")
    directory = InMemoryStorageNodeDirectory([node_a, node_b])

    selected = directory.select_node(
        NodeSelectionRequest(str(uuid4()), 0, frozenset({"node-a"}))
    )
    assert selected is node_b


def test_node_directory_fails_when_no_eligible_node_exists():
    directory = InMemoryStorageNodeDirectory([FakeNode("node-a")])
    with pytest.raises(NoEligibleStorageNodeError):
        directory.select_node(
            NodeSelectionRequest(str(uuid4()), 0, frozenset({"node-a"}))
        )


def test_node_directory_rejects_duplicate_identity_with_different_client():
    directory = InMemoryStorageNodeDirectory([FakeNode("node-a")])
    with pytest.raises(StorageNodeRegistrationError):
        directory.register(FakeNode("node-a"))


def test_challenge_issuer_builds_valid_envelope_from_commitment_context():
    generation_id = str(uuid4())
    placement = make_stored_placement(generation_id=generation_id, shard_index=1)
    shard = GenerationShard(generation_id, 1, 8192, b"x" * 32)
    context = NodeCommitmentContext(
        generation_id=generation_id,
        global_root=123,
        shard_index=1,
        shard_count=3,
        shard_root=456,
        shard_path=(11, 22),
        protocol="ENGRAM-SHARD-MERKLE/1",
    )

    class ContextBuilder:
        def build(self, requested_generation_id, requested_shard_index):
            assert requested_generation_id == generation_id
            assert requested_shard_index == 1
            return context

    config = ShardPoStCircuitConfig(
        n_shards=3,
        shard_bytes_len=8192,
        n_chunks=265,
        chunk_depth=9,
        shard_depth=2,
    )
    issuer = ChallengeContextStorageChallengeIssuer(
        context_builder=ContextBuilder(),
        circuit_config=config,
        chain_context_provider=lambda p, s: ChallengeChainContext(77, "block-77"),
        clock_ms=lambda: 123456,
        randbelow=lambda upper: upper - 1,
    )

    envelope = issuer.issue(placement, shard)
    assert envelope.commitment_context == context
    assert envelope.challenge.node_id == "node-a"
    assert envelope.challenge.generation_id == generation_id
    assert envelope.challenge.global_root == "123"
    assert envelope.challenge.epoch == 77
    assert envelope.challenge.block_id == "block-77"
    assert envelope.challenge.shard_index == 1
    assert envelope.challenge.chunk_index == 264
    assert envelope.challenge.issued_at == 123456


def test_challenge_issuer_rejects_non_stored_placement():
    generation_id = str(uuid4())
    pending = ShardPlacement(
        placement_id=str(uuid4()),
        generation_id=generation_id,
        shard_index=0,
        storage_node_id="node-a",
        storage_locator="locator",
        status=PlacementStatus.PENDING,
        created_at=1,
        updated_at=1,
    )
    shard = GenerationShard(generation_id, 0, 8192, b"x" * 32)
    config = ShardPoStCircuitConfig(3, 8192, 265, 9, 2)

    class ContextBuilder:
        def build(self, generation_id, shard_index):
            raise AssertionError("must not be called for a non-STORED placement")

    issuer = ChallengeContextStorageChallengeIssuer(
        context_builder=ContextBuilder(),
        circuit_config=config,
        chain_context_provider=lambda p, s: ChallengeChainContext(1, "block"),
    )
    with pytest.raises(StorageChallengeIssuanceError, match="STORED"):
        issuer.issue(pending, shard)


def test_challenge_issuer_rejects_invalid_chunk_index_provider():
    generation_id = str(uuid4())
    placement = make_stored_placement(generation_id=generation_id, shard_index=1)
    shard = GenerationShard(generation_id, 1, 8192, b"x" * 32)
    context = NodeCommitmentContext(generation_id, 123, 1, 3, 456, (11, 22), "test")

    class ContextBuilder:
        def build(self, generation_id, shard_index):
            return context

    issuer = ChallengeContextStorageChallengeIssuer(
        context_builder=ContextBuilder(),
        circuit_config=ShardPoStCircuitConfig(3, 8192, 265, 9, 2),
        chain_context_provider=lambda p, s: ChallengeChainContext(1, "block"),
        randbelow=lambda upper: upper,
    )
    with pytest.raises(StorageChallengeIssuanceError, match="out-of-range"):
        issuer.issue(placement, shard)
