from __future__ import annotations

from dataclasses import replace

import pytest

from engram.challenge.models import (
    NodeCommitmentContext,
    StorageChallenge,
    StorageChallengeEnvelope,
)
from engram.commitment.shard_merkle import global_tree, tree
from engram.commitment.shard_merkle.hashing import FIELD_MODULUS
from engram.zk.shard_post.witness import (
    ShardPoStCircuitConfigError,
    ShardPoStShardMismatchError,
    ShardPoStWitnessBuilder,
    ShardPoStWitnessError,
)


def _fake_chunk(data: bytes) -> int:
    return (len(data) * 1009 + int.from_bytes(data, "big") + 11) % FIELD_MODULUS


def _fake_parent(left: int, right: int) -> int:
    return (left * 131 + right * 17 + 23) % FIELD_MODULUS


def _fake_hash3(a: int, b: int, c: int) -> int:
    return (a * 1000003 + b * 1009 + c * 97 + 31) % FIELD_MODULUS


@pytest.fixture(autouse=True)
def fake_poseidon(monkeypatch):
    monkeypatch.setattr(tree, "hash_chunk", _fake_chunk)
    monkeypatch.setattr(tree, "hash_parent", _fake_parent)
    monkeypatch.setattr(tree, "poseidon_hash_3", _fake_hash3)
    monkeypatch.setattr(global_tree, "hash_parent", _fake_parent)
    monkeypatch.setattr(global_tree, "poseidon_hash_3", _fake_hash3)


def _envelope(shard_data: bytes, chunk_index: int = 1):
    local_tree = tree.build_shard_tree(shard_data)
    other_roots = (local_tree.root + 100, local_tree.root + 200)
    roots = (local_tree.root, *other_roots)
    global_merkle = global_tree.build_global_tree(roots)
    outer = global_merkle.proof(0)
    challenge = StorageChallenge(
        challenge_id="challenge-1",
        node_id="node-1",
        generation_id="generation-1",
        global_root=str(global_merkle.root),
        epoch=7,
        block_id="block-7",
        shard_index=0,
        chunk_index=chunk_index,
        issued_at=1_800_000_000_000,
    )
    context = NodeCommitmentContext(
        generation_id="generation-1",
        global_root=global_merkle.root,
        shard_index=0,
        shard_count=3,
        shard_root=local_tree.root,
        shard_path=outer.siblings,
        protocol="ENGRAM-SHARD-MERKLE/1",
    )
    return StorageChallengeEnvelope(challenge, context)


def test_builds_circom_compatible_witness_from_local_shard():
    shard = bytes(range(100))
    envelope = _envelope(shard, chunk_index=3)

    witness = ShardPoStWitnessBuilder.build(shard, envelope)

    assert witness.generation_id == "generation-1"
    assert witness.challenge_id == "challenge-1"
    assert witness.chunk_index == 3
    assert witness.chunk_length == 7
    assert witness.chunk_value == int.from_bytes(shard[93:100], "big")
    assert len(witness.chunk_path) == 2
    assert len(witness.shard_path) == 2
    assert witness.circuit.n_shards == 3
    assert witness.circuit.shard_bytes_len == 100
    assert witness.circuit.n_chunks == 4
    assert witness.circuit.chunk_depth == 2
    assert witness.circuit.shard_depth == 2

    circom = witness.to_circom_input()
    assert circom["globalRoot"] == str(witness.global_root)
    assert circom["shardIndex"] == "0"
    assert circom["chunkIndex"] == "3"
    assert circom["chunkValue"] == str(witness.chunk_value)
    assert circom["chunkPath"] == [str(x) for x in witness.chunk_path]
    assert circom["shardPath"] == [str(x) for x in witness.shard_path]


def test_rejects_local_shard_that_does_not_match_committed_root():
    envelope = _envelope(bytes(range(100)))
    with pytest.raises(ShardPoStShardMismatchError, match="local shard Merkle root"):
        ShardPoStWitnessBuilder.build(b"x" * 100, envelope)


def test_rejects_chunk_index_outside_local_shard():
    envelope = _envelope(bytes(range(100)), chunk_index=99)
    with pytest.raises(ShardPoStShardMismatchError, match="outside"):
        ShardPoStWitnessBuilder.build(bytes(range(100)), envelope)


def test_rejects_invalid_global_path():
    envelope = _envelope(bytes(range(100)))
    bad_context = NodeCommitmentContext(
        generation_id=envelope.commitment_context.generation_id,
        global_root=(envelope.commitment_context.global_root + 1) % FIELD_MODULUS,
        shard_index=0,
        shard_count=3,
        shard_root=envelope.commitment_context.shard_root,
        shard_path=envelope.commitment_context.shard_path,
        protocol=envelope.commitment_context.protocol,
    )
    bad_envelope = StorageChallengeEnvelope(
        challenge=replace(envelope.challenge, global_root=str(bad_context.global_root)),
        commitment_context=bad_context,
    )
    with pytest.raises(ShardPoStShardMismatchError, match="global root"):
        ShardPoStWitnessBuilder.build(bytes(range(100)), bad_envelope)


def test_rejects_shard_too_small_for_current_circuit():
    envelope = _envelope(bytes(range(100)))
    with pytest.raises(ShardPoStCircuitConfigError, match="more than 31"):
        ShardPoStWitnessBuilder.build(b"a" * 31, envelope)


def test_rejects_single_shard_generation_for_current_circuit():
    shard = bytes(range(100))
    local_tree = tree.build_shard_tree(shard)
    global_merkle = global_tree.build_global_tree((local_tree.root,))
    challenge = StorageChallenge(
        challenge_id="challenge-1", node_id="node-1", generation_id="generation-1",
        global_root=str(global_merkle.root), epoch=1, block_id="block-1",
        shard_index=0, chunk_index=0, issued_at=1,
    )
    context = NodeCommitmentContext(
        generation_id="generation-1", global_root=global_merkle.root,
        shard_index=0, shard_count=1, shard_root=local_tree.root,
        shard_path=(), protocol="ENGRAM-SHARD-MERKLE/1",
    )
    with pytest.raises(ShardPoStCircuitConfigError, match="at least 2 shards"):
        ShardPoStWitnessBuilder.build(shard, StorageChallengeEnvelope(challenge, context))


def test_rejects_non_bytes_input():
    envelope = _envelope(bytes(range(100)))
    with pytest.raises(ShardPoStWitnessError):
        ShardPoStWitnessBuilder.build(bytearray(range(100)), envelope)
