from __future__ import annotations

import hashlib

import pytest

from engram.challenge.models import (
    NodeCommitmentContext,
    StorageChallenge,
    StorageChallengeEnvelope,
)
from engram.processing.storage.backends.filesystem import FilesystemStorageBackend
from engram.processing.storage.config import FilesystemStorageConfig
from engram.processing.storage.nodes import NodeIdentity, StoreShardRequest
from engram.processing.storage.nodes.exceptions import (
    StorageNodeChallengeError,
    StorageNodeIntegrityError,
    StorageNodeShardNotFoundError,
)
from engram.processing.storage.nodes.mock_node import MockStorageNode
from engram.processing.storage.nodes.signing import (
    Ed25519NodeSigner,
    canonical_challenge_response_payload,
    verify_node_signature,
)
from engram.processing.storage.nodes.signing.payloads import (
    ChallengeResponseSigningFields,
)
from engram.zk.shard_post.models import (
    CircuitArtifactId,
    Groth16Proof,
    ShardPoStCircuitConfig,
    ShardPoStProofResult,
    ShardPoStPublicInputs,
)
from engram.zk.shard_post.witness import ShardPoStWitness


SHARD = bytes((i * 17 + 3) % 256 for i in range(128))


@pytest.fixture(autouse=True)
def fake_witness_builder(monkeypatch):
    witness = ShardPoStWitness(
        generation_id="generation-1",
        challenge_id="challenge-1",
        global_root=1234,
        shard_index=1,
        chunk_index=2,
        chunk_value=99,
        chunk_path=(10, 20, 30),
        shard_path=(11, 22),
        chunk_length=31,
        circuit=ShardPoStCircuitConfig(
            n_shards=3,
            shard_bytes_len=len(SHARD),
            n_chunks=5,
            chunk_depth=3,
            shard_depth=2,
        ),
    )
    monkeypatch.setattr(
        "engram.processing.storage.nodes.mock_node.ShardPoStWitnessBuilder.build",
        lambda shard_data, envelope: witness,
    )


class FakeProver:
    def __init__(self, *, result=None, error=None):
        self.result = result
        self.error = error
        self.received_witness = None

    def prove(self, witness):
        self.received_witness = witness
        if self.error:
            raise self.error
        return self.result


def make_envelope(*, node_id="miner-1"):
    challenge = StorageChallenge(
        challenge_id="challenge-1",
        node_id=node_id,
        generation_id="generation-1",
        global_root="1234",
        epoch=42,
        block_id="block-42",
        shard_index=1,
        chunk_index=2,
        issued_at=1_800_000_000_000,
    )
    context = NodeCommitmentContext(
        generation_id="generation-1",
        global_root=1234,
        shard_index=1,
        shard_count=3,
        shard_root=5678,
        shard_path=(11, 22),
        protocol="ENGRAM-SHARD-MERKLE/1",
    )
    return StorageChallengeEnvelope(challenge, context)


def make_proof_result():
    proof = Groth16Proof(
        pi_a=("1", "2", "1"),
        pi_b=(("3", "4"), ("5", "6"), ("1", "0")),
        pi_c=("7", "8", "1"),
    )
    return ShardPoStProofResult(
        generation_id="generation-1",
        challenge_id="challenge-1",
        artifact_id=CircuitArtifactId(
            circuit_id="circuit-1",
            source_hash="a" * 64,
            r1cs_hash="b" * 64,
            setup_id="setup-1",
        ),
        public_inputs=ShardPoStPublicInputs(
            global_root=1234,
            shard_index=1,
            chunk_index=2,
        ),
        proof=proof,
    )


def make_node(tmp_path, prover, signer=None):
    signer = signer or Ed25519NodeSigner.generate()
    backend = FilesystemStorageBackend(
        FilesystemStorageConfig(root_dir=tmp_path / "node-storage")
    )
    node = MockStorageNode(
        NodeIdentity("miner-1"),
        backend,
        signer,
        clock_ms=lambda: 1_800_000_000_123,
        prover=prover,
    )
    return node, signer


def store_shard(node):
    node.store_shard(
        StoreShardRequest(
            placement_id="placement-1",
            generation_id="generation-1",
            shard_index=1,
            shard_hash=hashlib.sha256(SHARD).hexdigest(),
            shard_size=len(SHARD),
            storage_locator="generations/generation-1/shards/1",
            shard_data=SHARD,
        )
    )


def test_prove_storage_reads_local_shard_and_returns_signed_response(
    tmp_path, monkeypatch
):
    expected_witness = ShardPoStWitness(
        generation_id="generation-1",
        challenge_id="challenge-1",
        global_root=1234,
        shard_index=1,
        chunk_index=2,
        chunk_value=99,
        chunk_path=(10, 20, 30),
        shard_path=(11, 22),
        chunk_length=31,
        circuit=ShardPoStCircuitConfig(
            n_shards=3,
            shard_bytes_len=len(SHARD),
            n_chunks=5,
            chunk_depth=3,
            shard_depth=2,
        ),
    )
    builder_calls = []

    def build_witness(shard_data, envelope):
        builder_calls.append((shard_data, envelope))
        return expected_witness

    monkeypatch.setattr(
        "engram.processing.storage.nodes.mock_node.ShardPoStWitnessBuilder.build",
        build_witness,
    )
    prover = FakeProver(result=make_proof_result())
    node, signer = make_node(tmp_path, prover)
    store_shard(node)
    envelope = make_envelope()

    response = node.prove_storage(envelope)

    assert builder_calls == [(SHARD, envelope)]
    assert prover.received_witness is expected_witness
    assert response.node_id == "miner-1"
    assert response.challenge_id == "challenge-1"
    assert response.generation_id == "generation-1"
    assert response.shard_index == 1
    assert response.chunk_index == 2
    assert response.public_inputs == {
        "globalRoot": "1234",
        "shardIndex": "1",
        "chunkIndex": "2",
    }
    assert response.proof == make_proof_result().proof.to_mapping()
    assert response.issued_at == 1_800_000_000_123

    fields = ChallengeResponseSigningFields(
        node_id=response.node_id,
        challenge_id=response.challenge_id,
        generation_id=response.generation_id,
        shard_index=response.shard_index,
        chunk_index=response.chunk_index,
        public_inputs=response.public_inputs,
        proof=response.proof,
        issued_at=response.issued_at,
    )
    payload = canonical_challenge_response_payload(envelope.challenge, fields)
    assert verify_node_signature(signer.public_key, payload, response.signature)


def test_prove_storage_requires_configured_prover(tmp_path):
    node, _ = make_node(tmp_path, prover=None)
    with pytest.raises(StorageNodeChallengeError, match="not configured"):
        node.prove_storage(make_envelope())


def test_prove_storage_rejects_challenge_for_another_node(tmp_path):
    node, _ = make_node(tmp_path, prover=FakeProver(result=make_proof_result()))
    with pytest.raises(StorageNodeChallengeError, match="does not match"):
        node.prove_storage(make_envelope(node_id="another-node"))


def test_prove_storage_preserves_missing_shard_error(tmp_path):
    node, _ = make_node(tmp_path, prover=FakeProver(result=make_proof_result()))
    with pytest.raises(StorageNodeShardNotFoundError):
        node.prove_storage(make_envelope())


def test_prove_storage_rejects_prover_result_bound_to_another_challenge(tmp_path):
    bad = make_proof_result()
    from dataclasses import replace
    bad = replace(bad, challenge_id="other-challenge")
    prover = FakeProver(result=bad)
    node, _ = make_node(tmp_path, prover=prover)
    store_shard(node)

    with pytest.raises(StorageNodeIntegrityError, match="prover result"):
        node.prove_storage(make_envelope())


def test_prove_storage_rejects_public_inputs_not_matching_challenge(tmp_path):
    from dataclasses import replace
    bad = replace(
        make_proof_result(),
        public_inputs=ShardPoStPublicInputs(
            global_root=9999,
            shard_index=1,
            chunk_index=2,
        ),
    )
    node, _ = make_node(tmp_path, prover=FakeProver(result=bad))
    store_shard(node)

    with pytest.raises(StorageNodeIntegrityError, match="public inputs"):
        node.prove_storage(make_envelope())


def test_prove_storage_maps_prover_failure_to_challenge_error(tmp_path):
    node, _ = make_node(
        tmp_path,
        prover=FakeProver(error=RuntimeError("proving failed")),
    )
    store_shard(node)

    with pytest.raises(StorageNodeChallengeError, match="could not produce"):
        node.prove_storage(make_envelope())
