"""Versioned canonical payload builders for storage-node statements."""

from __future__ import annotations

import hashlib

from engram.challenge.models import ChallengeResponse, StorageChallenge
from engram.processing.exceptions import InvalidArtifactError
from engram.processing.storage.nodes.models import StoreShardResult
from engram.processing.storage.nodes.signing.canonical import (
    canonical_json_bytes,
    encode_sha256_hex,
    encode_string,
    encode_uint64,
)

STORAGE_ACK_DOMAIN = b"ENGRAM/STORAGE_NODE/ACK/v1"
STORAGE_CHALLENGE_RESPONSE_DOMAIN = (
    b"ENGRAM/STORAGE_NODE/CHALLENGE_RESPONSE/v1"
)


def canonical_storage_ack_payload(result: StoreShardResult) -> bytes:
    """Build the exact bytes signed by a node for a storage ACK.

    The signature field itself is intentionally excluded.
    """
    if not isinstance(result, StoreShardResult):
        raise TypeError("result must be a StoreShardResult")
    return b"".join(
        (
            STORAGE_ACK_DOMAIN,
            encode_string(result.node_id),
            encode_string(result.placement_id),
            encode_string(result.generation_id),
            encode_uint64(result.shard_index),
            encode_string(result.storage_locator),
            encode_sha256_hex(result.shard_hash),
            encode_uint64(result.stored_size),
            encode_uint64(result.issued_at),
        )
    )


def canonical_challenge_response_payload(
    challenge: StorageChallenge,
    response: ChallengeResponse,
) -> bytes:
    """Bind a signed response to its complete network-issued challenge.

    Proof and public-input maps are canonical-JSON encoded and SHA-256 hashed,
    keeping the signed binary statement compact and deterministic.
    """
    if not isinstance(challenge, StorageChallenge):
        raise TypeError("challenge must be a StorageChallenge")
    if not isinstance(response, ChallengeResponse):
        raise TypeError("response must be a ChallengeResponse")

    expected = (
        ("node_id", challenge.node_id, response.node_id),
        ("challenge_id", challenge.challenge_id, response.challenge_id),
        ("generation_id", challenge.generation_id, response.generation_id),
        ("shard_index", challenge.shard_index, response.shard_index),
        ("chunk_index", challenge.chunk_index, response.chunk_index),
    )
    for field, challenge_value, response_value in expected:
        if challenge_value != response_value:
            raise InvalidArtifactError(
                f"challenge response {field} does not match the challenge"
            )

    public_inputs_bytes = canonical_json_bytes(response.public_inputs)
    proof_bytes = canonical_json_bytes(response.proof)
    public_inputs_hash = hashlib.sha256(public_inputs_bytes).digest()
    proof_hash = hashlib.sha256(proof_bytes).digest()

    return b"".join(
        (
            STORAGE_CHALLENGE_RESPONSE_DOMAIN,
            encode_string(challenge.node_id),
            encode_string(challenge.challenge_id),
            encode_string(challenge.generation_id),
            encode_string(challenge.global_root),
            encode_uint64(challenge.epoch),
            encode_string(challenge.block_id),
            encode_uint64(challenge.shard_index),
            encode_uint64(challenge.chunk_index),
            encode_uint64(challenge.issued_at),
            encode_uint64(response.issued_at),
            public_inputs_hash,
            proof_hash,
        )
    )
