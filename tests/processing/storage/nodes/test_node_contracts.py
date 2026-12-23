from __future__ import annotations

import hashlib

import pytest

from engram.challenge.models import ChallengeResponse, StorageChallenge
from engram.processing.exceptions import InvalidArtifactError
from engram.processing.storage.nodes import (
    NodeIdentity,
    ReadShardRequest,
    StorageNodeClient,
    StoreShardRequest,
    StoreShardResult,
)


def test_node_identity_requires_non_empty_id() -> None:
    with pytest.raises(InvalidArtifactError):
        NodeIdentity(node_id="")


def test_store_shard_request_validates_content_metadata() -> None:
    data = b"encoded-shard"
    request = StoreShardRequest(
        placement_id="placement-1",
        generation_id="generation-1",
        shard_index=0,
        shard_hash=hashlib.sha256(data).hexdigest(),
        shard_size=len(data),
        storage_locator="generations/generation-1/shards/0",
        shard_data=data,
    )
    assert request.shard_data == data

    with pytest.raises(InvalidArtifactError):
        StoreShardRequest(
            placement_id="placement-1",
            generation_id="generation-1",
            shard_index=0,
            shard_hash=hashlib.sha256(data).hexdigest(),
            shard_size=len(data) + 1,
            storage_locator="locator",
            shard_data=data,
        )


def test_store_shard_result_requires_signature() -> None:
    with pytest.raises(InvalidArtifactError):
        StoreShardResult(
            node_id="node-1",
            placement_id="placement-1",
            generation_id="generation-1",
            shard_index=0,
            storage_locator="locator",
            shard_hash="0" * 64,
            stored_size=10,
            issued_at=1,
            signature=b"",
        )


def test_challenge_models_validate_context_and_proof() -> None:
    challenge = StorageChallenge(
        challenge_id="challenge-1",
        node_id="node-1",
        generation_id="generation-1",
        global_root="123456",
        epoch=1,
        block_id="block-1",
        shard_index=0,
        chunk_index=2,
        issued_at=100,
    )
    assert challenge.chunk_index == 2

    response = ChallengeResponse(
        node_id="node-1",
        challenge_id="challenge-1",
        generation_id="generation-1",
        shard_index=0,
        chunk_index=2,
        public_inputs={"globalRoot": "123456"},
        proof={"pi_a": ["1", "2"]},
        issued_at=101,
        signature=b"signature",
    )
    assert response.proof["pi_a"] == ["1", "2"]


def test_read_shard_request_is_validated() -> None:
    assert ReadShardRequest("generation-1", 0, "locator").shard_index == 0


def test_storage_node_client_is_structural_protocol() -> None:
    class Client:
        @property
        def identity(self) -> NodeIdentity:
            return NodeIdentity("node-1")

        @property
        def public_key(self) -> bytes:
            return b"k" * 32

        def store_shard(self, request: StoreShardRequest) -> StoreShardResult:
            raise NotImplementedError

        def read_shard(self, request):
            raise NotImplementedError

        def prove_storage(self, challenge):
            raise NotImplementedError

        def has_shard(self, generation_id, shard_index, storage_locator):
            return False

    assert isinstance(Client(), StorageNodeClient)
