from __future__ import annotations

import base64
from dataclasses import asdict
import hashlib
import json
from uuid import uuid4

import pytest

from engram.application.verification.storage_receipt_verifier import (
    StorageEvidenceBindingError,
    StorageNodePublicKeyNotFoundError,
    StorageNodeSignatureError,
    StorageProofInvalidError,
    StorageReceiptVerifier,
)
from engram.challenge.models import ChallengeResponse, StorageChallenge
from engram.metadata.physical.models import (
    GenerationShard,
    PlacementStatus,
    ReceiptType,
    ShardPlacement,
)
from engram.processing.storage.nodes.models import StoreShardResult
from engram.processing.storage.nodes.signing import (
    ChallengeResponseSigningFields,
    Ed25519NodeSigner,
    StorageAckSigningFields,
    canonical_challenge_response_payload,
    canonical_storage_ack_payload,
)

NODE_ID = "node-1"
NOW = 10_000
SHARD_BYTES = b"committed-shard-data"
SHARD_HASH = hashlib.sha256(SHARD_BYTES).digest()


class FakeShardPoStVerifier:
    def __init__(self, result: bool = True) -> None:
        self.result = result
        self.calls = []

    def verify(self, challenge, response) -> bool:
        self.calls.append((challenge, response))
        return self.result


def make_placement(*, status=PlacementStatus.PENDING) -> ShardPlacement:
    created = 1_000
    stored = 1_500 if status in {
        PlacementStatus.STORED, PlacementStatus.VERIFIED, PlacementStatus.LOST
    } else None
    verified = 2_500 if status is PlacementStatus.VERIFIED else None
    return ShardPlacement(
        placement_id=str(uuid4()),
        generation_id=str(uuid4()),
        shard_index=1,
        storage_node_id=NODE_ID,
        storage_locator="generations/test/shards/1",
        status=status,
        created_at=created,
        updated_at=max(created, stored or created, verified or created),
        stored_at=stored,
        verified_at=verified,
    )


def make_shard(placement: ShardPlacement) -> GenerationShard:
    return GenerationShard(
        generation_id=placement.generation_id,
        shard_index=placement.shard_index,
        shard_size=len(SHARD_BYTES),
        shard_hash=SHARD_HASH,
    )


def make_challenge(placement: ShardPlacement) -> StorageChallenge:
    return StorageChallenge(
        challenge_id="challenge-1",
        node_id=NODE_ID,
        generation_id=placement.generation_id,
        global_root="123456789",
        epoch=7,
        block_id="block-7",
        shard_index=placement.shard_index,
        chunk_index=5,
        issued_at=2_000,
    )


def make_ack(placement: ShardPlacement, shard: GenerationShard, signer):
    fields = StorageAckSigningFields(
        node_id=NODE_ID,
        placement_id=placement.placement_id,
        generation_id=placement.generation_id,
        shard_index=placement.shard_index,
        storage_locator=placement.storage_locator,
        shard_hash=shard.shard_hash.hex(),
        stored_size=shard.shard_size,
        issued_at=1_200,
    )
    return StoreShardResult(
        **{
            **asdict(fields),
            "signature": signer.sign(canonical_storage_ack_payload(fields)),
        }
    )


def make_response(challenge: StorageChallenge, signer) -> ChallengeResponse:
    public_inputs = {
        "globalRoot": challenge.global_root,
        "shardIndex": str(challenge.shard_index),
        "chunkIndex": str(challenge.chunk_index),
    }
    proof = {
        "protocol": "groth16",
        "curve": "bn128",
        "pi_a": ["1", "2", "1"],
        "pi_b": [["3", "4"], ["5", "6"], ["1", "0"]],
        "pi_c": ["7", "8", "1"],
    }
    fields = ChallengeResponseSigningFields(
        node_id=challenge.node_id,
        challenge_id=challenge.challenge_id,
        generation_id=challenge.generation_id,
        shard_index=challenge.shard_index,
        chunk_index=challenge.chunk_index,
        public_inputs=public_inputs,
        proof=proof,
        issued_at=2_100,
    )
    return ChallengeResponse(
        node_id=fields.node_id,
        challenge_id=fields.challenge_id,
        generation_id=fields.generation_id,
        shard_index=fields.shard_index,
        chunk_index=fields.chunk_index,
        public_inputs=public_inputs,
        proof=proof,
        issued_at=fields.issued_at,
        signature=signer.sign(canonical_challenge_response_payload(challenge, fields)),
    )


def make_verifier(signer, post_verifier=None) -> StorageReceiptVerifier:
    return StorageReceiptVerifier(
        {NODE_ID: signer.public_key},
        post_verifier or FakeShardPoStVerifier(),
        clock_ms=lambda: NOW,
    )


def test_verify_storage_ack_returns_signed_persistable_receipt():
    signer = Ed25519NodeSigner.generate()
    placement = make_placement()
    shard = make_shard(placement)
    ack = make_ack(placement, shard, signer)

    receipt = make_verifier(signer).verify_storage_ack(placement, shard, ack)

    assert receipt.receipt_type is ReceiptType.STORAGE_ACK
    assert receipt.placement_id == placement.placement_id
    assert receipt.shard_hash == shard.shard_hash
    assert receipt.stored_size == shard.shard_size
    evidence = json.loads(receipt.receipt_data)
    assert evidence["receipt_type"] == ReceiptType.STORAGE_ACK.value
    assert base64.b64decode(evidence["signature"]) == ack.signature


def test_verify_storage_ack_rejects_bad_signature():
    signer = Ed25519NodeSigner.generate()
    placement = make_placement()
    shard = make_shard(placement)
    ack = make_ack(placement, shard, signer)
    tampered = StoreShardResult(
        node_id=ack.node_id,
        placement_id=ack.placement_id,
        generation_id=ack.generation_id,
        shard_index=ack.shard_index,
        storage_locator=ack.storage_locator,
        shard_hash=ack.shard_hash,
        stored_size=ack.stored_size,
        issued_at=ack.issued_at,
        signature=ack.signature[:-1] + bytes([ack.signature[-1] ^ 1]),
    )
    with pytest.raises(StorageNodeSignatureError):
        make_verifier(signer).verify_storage_ack(placement, shard, tampered)


def test_verify_storage_ack_rejects_wrong_placement_binding():
    signer = Ed25519NodeSigner.generate()
    placement = make_placement()
    shard = make_shard(placement)
    ack = make_ack(placement, shard, signer)
    other = make_placement()
    with pytest.raises(StorageEvidenceBindingError):
        make_verifier(signer).verify_storage_ack(other, shard, ack)


def test_verify_storage_ack_rejects_unknown_node_key():
    signer = Ed25519NodeSigner.generate()
    placement = make_placement()
    shard = make_shard(placement)
    ack = make_ack(placement, shard, signer)
    verifier = StorageReceiptVerifier({}, FakeShardPoStVerifier(), clock_ms=lambda: NOW)
    with pytest.raises(StorageNodePublicKeyNotFoundError):
        verifier.verify_storage_ack(placement, shard, ack)


def test_verify_challenge_response_checks_signature_and_groth16_then_returns_receipt():
    signer = Ed25519NodeSigner.generate()
    placement = make_placement(status=PlacementStatus.STORED)
    shard = make_shard(placement)
    challenge = make_challenge(placement)
    response = make_response(challenge, signer)
    post = FakeShardPoStVerifier(True)

    receipt = make_verifier(signer, post).verify_storage_challenge_response(
        placement, shard, challenge, response
    )

    assert post.calls == [(challenge, response)]
    assert receipt.receipt_type is ReceiptType.STORAGE_VERIFICATION
    assert receipt.issued_at == response.issued_at
    evidence = json.loads(receipt.receipt_data)
    assert evidence["challenge"]["challenge_id"] == challenge.challenge_id
    assert evidence["response"]["proof"] == dict(response.proof)
    assert base64.b64decode(evidence["response"]["signature"]) == response.signature


def test_verify_challenge_response_rejects_invalid_groth16_proof():
    signer = Ed25519NodeSigner.generate()
    placement = make_placement(status=PlacementStatus.STORED)
    shard = make_shard(placement)
    challenge = make_challenge(placement)
    response = make_response(challenge, signer)
    with pytest.raises(StorageProofInvalidError):
        make_verifier(signer, FakeShardPoStVerifier(False)).verify_storage_challenge_response(
            placement, shard, challenge, response
        )


def test_verify_challenge_response_rejects_wrong_challenge_placement_binding():
    signer = Ed25519NodeSigner.generate()
    placement = make_placement(status=PlacementStatus.STORED)
    shard = make_shard(placement)
    challenge = make_challenge(placement)
    wrong_challenge = StorageChallenge(
        challenge_id=challenge.challenge_id,
        node_id=challenge.node_id,
        generation_id=challenge.generation_id,
        global_root=challenge.global_root,
        epoch=challenge.epoch,
        block_id=challenge.block_id,
        shard_index=0,
        chunk_index=challenge.chunk_index,
        issued_at=challenge.issued_at,
    )
    response = make_response(challenge, signer)
    with pytest.raises(StorageEvidenceBindingError):
        make_verifier(signer).verify_storage_challenge_response(
            placement, shard, wrong_challenge, response
        )


def test_verify_challenge_response_rejects_bad_signature_before_groth16():
    signer = Ed25519NodeSigner.generate()
    placement = make_placement(status=PlacementStatus.STORED)
    shard = make_shard(placement)
    challenge = make_challenge(placement)
    response = make_response(challenge, signer)
    tampered = ChallengeResponse(
        node_id=response.node_id,
        challenge_id=response.challenge_id,
        generation_id=response.generation_id,
        shard_index=response.shard_index,
        chunk_index=response.chunk_index,
        public_inputs=response.public_inputs,
        proof=response.proof,
        issued_at=response.issued_at,
        signature=response.signature[:-1] + bytes([response.signature[-1] ^ 1]),
    )
    post = FakeShardPoStVerifier(True)
    with pytest.raises(StorageNodeSignatureError):
        make_verifier(signer, post).verify_storage_challenge_response(
            placement, shard, challenge, tampered
        )
    assert post.calls == []
