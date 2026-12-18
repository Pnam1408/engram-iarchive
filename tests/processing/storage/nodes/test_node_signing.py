from __future__ import annotations

import hashlib

import pytest

from engram.challenge.models import StorageChallenge
from engram.processing.exceptions import InvalidArtifactError
from engram.processing.storage.nodes.signing import (
    ChallengeResponseSigningFields,
    Ed25519NodeSigner,
    STORAGE_ACK_DOMAIN,
    STORAGE_CHALLENGE_RESPONSE_DOMAIN,
    StorageAckSigningFields,
    canonical_challenge_response_payload,
    canonical_json_bytes,
    canonical_storage_ack_payload,
    verify_node_signature,
)


def make_ack_fields(**overrides) -> StorageAckSigningFields:
    values = {
        "node_id": "node-1",
        "placement_id": "placement-1",
        "generation_id": "generation-1",
        "shard_index": 2,
        "storage_locator": "generations/generation-1/shards/2",
        "shard_hash": hashlib.sha256(b"shard").hexdigest(),
        "stored_size": 5,
        "issued_at": 123456,
    }
    values.update(overrides)
    return StorageAckSigningFields(**values)


def make_challenge(**overrides) -> StorageChallenge:
    values = {
        "challenge_id": "challenge-1",
        "node_id": "node-1",
        "generation_id": "generation-1",
        "global_root": "123456789",
        "epoch": 7,
        "block_id": "block-7",
        "shard_index": 2,
        "chunk_index": 9,
        "issued_at": 123400,
    }
    values.update(overrides)
    return StorageChallenge(**values)


def make_response_fields(**overrides) -> ChallengeResponseSigningFields:
    values = {
        "node_id": "node-1",
        "challenge_id": "challenge-1",
        "generation_id": "generation-1",
        "shard_index": 2,
        "chunk_index": 9,
        "public_inputs": {"globalRoot": "123456789", "shardIndex": "2"},
        "proof": {"pi_a": ["1", "2"], "pi_b": [["3", "4"], ["5", "6"]]},
        "issued_at": 123500,
    }
    values.update(overrides)
    return ChallengeResponseSigningFields(**values)


def test_ack_payload_is_deterministic_without_signature_field() -> None:
    first = canonical_storage_ack_payload(make_ack_fields())
    second = canonical_storage_ack_payload(make_ack_fields())
    assert first == second
    assert first.startswith(STORAGE_ACK_DOMAIN)


def test_ack_payload_changes_when_signed_field_changes() -> None:
    baseline = canonical_storage_ack_payload(make_ack_fields())
    changed = canonical_storage_ack_payload(make_ack_fields(shard_index=3))
    assert baseline != changed


def test_challenge_response_payload_is_deterministic() -> None:
    challenge = make_challenge()
    first = canonical_challenge_response_payload(challenge, make_response_fields())
    second = canonical_challenge_response_payload(
        challenge,
        make_response_fields(
            proof={"pi_b": [["3", "4"], ["5", "6"]], "pi_a": ["1", "2"]}
        ),
    )
    assert first == second
    assert first.startswith(STORAGE_CHALLENGE_RESPONSE_DOMAIN)


def test_challenge_response_payload_binds_challenge_context() -> None:
    fields = make_response_fields()
    baseline = canonical_challenge_response_payload(make_challenge(), fields)
    changed = canonical_challenge_response_payload(make_challenge(epoch=8), fields)
    assert baseline != changed


@pytest.mark.parametrize(
    "field,value",
    [
        ("node_id", "node-2"),
        ("challenge_id", "challenge-2"),
        ("generation_id", "generation-2"),
        ("shard_index", 3),
        ("chunk_index", 10),
    ],
)
def test_challenge_response_rejects_mismatched_context(field, value) -> None:
    with pytest.raises(InvalidArtifactError):
        canonical_challenge_response_payload(
            make_challenge(), make_response_fields(**{field: value})
        )


def test_canonical_json_sorts_keys_and_rejects_floats() -> None:
    assert canonical_json_bytes({"b": 2, "a": 1}) == b'{"a":1,"b":2}'
    with pytest.raises(InvalidArtifactError):
        canonical_json_bytes({"value": 1.25})


def test_ed25519_node_signer_round_trip() -> None:
    signer = Ed25519NodeSigner.generate()
    payload = canonical_storage_ack_payload(make_ack_fields())
    signature = signer.sign(payload)

    assert len(signer.public_key) == 32
    assert len(signature) == 64
    assert verify_node_signature(signer.public_key, payload, signature)
    assert not verify_node_signature(signer.public_key, payload + b"x", signature)
    assert not verify_node_signature(signer.public_key, payload, signature[:-1] + b"x")


def test_ed25519_signer_can_be_restored_from_raw_private_key() -> None:
    raw_private_key = bytes(range(32))
    original = Ed25519NodeSigner.from_private_bytes(raw_private_key)
    restored = Ed25519NodeSigner.from_private_bytes(raw_private_key)
    assert restored.public_key == original.public_key


def test_ed25519_signer_rejects_invalid_inputs() -> None:
    with pytest.raises(ValueError):
        Ed25519NodeSigner.from_private_bytes(b"short")
    with pytest.raises(TypeError):
        Ed25519NodeSigner.generate().sign("not-bytes")  # type: ignore[arg-type]


def test_ack_signature_cannot_be_reused_for_challenge_response() -> None:
    signer = Ed25519NodeSigner.generate()
    ack_payload = canonical_storage_ack_payload(make_ack_fields())
    challenge_payload = canonical_challenge_response_payload(
        make_challenge(), make_response_fields()
    )
    signature = signer.sign(ack_payload)
    assert not verify_node_signature(signer.public_key, challenge_payload, signature)


def test_challenge_response_payload_changes_when_proof_changes() -> None:
    challenge = make_challenge()
    baseline = canonical_challenge_response_payload(challenge, make_response_fields())
    changed = canonical_challenge_response_payload(
        challenge, make_response_fields(proof={"pi_a": ["changed", "2"]})
    )
    assert baseline != changed


def test_challenge_response_payload_changes_when_public_inputs_change() -> None:
    challenge = make_challenge()
    baseline = canonical_challenge_response_payload(challenge, make_response_fields())
    changed = canonical_challenge_response_payload(
        challenge, make_response_fields(public_inputs={"globalRoot": "different"})
    )
    assert baseline != changed


def test_payload_builders_reject_transport_result_models() -> None:
    from engram.challenge.models import ChallengeResponse
    from engram.processing.storage.nodes.models import StoreShardResult

    with pytest.raises(TypeError):
        canonical_storage_ack_payload(StoreShardResult(  # type: ignore[arg-type]
            node_id="n", placement_id="p", generation_id="g", shard_index=0,
            storage_locator="loc", shard_hash=hashlib.sha256(b"x").hexdigest(),
            stored_size=1, issued_at=1, signature=b"s",
        ))

    with pytest.raises(TypeError):
        canonical_challenge_response_payload(
            make_challenge(),
            ChallengeResponse(  # type: ignore[arg-type]
                node_id="node-1", challenge_id="challenge-1", generation_id="generation-1",
                shard_index=2, chunk_index=9, public_inputs={"x": "1"},
                proof={"p": "1"}, issued_at=1, signature=b"s",
            ),
        )
