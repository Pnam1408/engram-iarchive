"""Versioned canonical payload builders for storage-node statements.

Signing-field models intentionally exclude signatures. This avoids a circular
construction dependency: canonical bytes are built first, signed second, and
only then is the signed transport/result model instantiated.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass

from engram.challenge.models import StorageChallenge
from engram.processing.exceptions import InvalidArtifactError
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


@dataclass(frozen=True, slots=True)
class StorageAckSigningFields:
    """Fields covered by a storage ACK signature; ``issued_at`` is Unix ms."""

    node_id: str
    placement_id: str
    generation_id: str
    shard_index: int
    storage_locator: str
    shard_hash: str
    stored_size: int
    issued_at: int


@dataclass(frozen=True, slots=True)
class ChallengeResponseSigningFields:
    """Response fields covered by a challenge-response signature.

    ``issued_at`` is Unix milliseconds. The challenge itself is passed
    separately so every network-issued context field is included in the
    signature and response fields can be checked against it.
    """

    node_id: str
    challenge_id: str
    generation_id: str
    shard_index: int
    chunk_index: int
    public_inputs: Mapping[str, object]
    proof: Mapping[str, object]
    issued_at: int


def canonical_storage_ack_payload(fields: StorageAckSigningFields) -> bytes:
    """Build canonical bytes for a Storage ACK, before a signature exists."""
    if not isinstance(fields, StorageAckSigningFields):
        raise TypeError("fields must be a StorageAckSigningFields")
    return b"".join(
        (
            STORAGE_ACK_DOMAIN,
            encode_string(fields.node_id),
            encode_string(fields.placement_id),
            encode_string(fields.generation_id),
            encode_uint64(fields.shard_index),
            encode_string(fields.storage_locator),
            encode_sha256_hex(fields.shard_hash),
            encode_uint64(fields.stored_size),
            encode_uint64(fields.issued_at),
        )
    )


def canonical_challenge_response_payload(
    challenge: StorageChallenge,
    fields: ChallengeResponseSigningFields,
) -> bytes:
    """Build canonical bytes binding a response to its full challenge."""
    if not isinstance(challenge, StorageChallenge):
        raise TypeError("challenge must be a StorageChallenge")
    if not isinstance(fields, ChallengeResponseSigningFields):
        raise TypeError("fields must be a ChallengeResponseSigningFields")

    expected = (
        ("node_id", challenge.node_id, fields.node_id),
        ("challenge_id", challenge.challenge_id, fields.challenge_id),
        ("generation_id", challenge.generation_id, fields.generation_id),
        ("shard_index", challenge.shard_index, fields.shard_index),
        ("chunk_index", challenge.chunk_index, fields.chunk_index),
    )
    for field, challenge_value, response_value in expected:
        if challenge_value != response_value:
            raise InvalidArtifactError(
                f"challenge response {field} does not match the challenge"
            )

    public_inputs_bytes = canonical_json_bytes(fields.public_inputs)
    proof_bytes = canonical_json_bytes(fields.proof)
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
            encode_uint64(fields.issued_at),
            public_inputs_hash,
            proof_hash,
        )
    )
