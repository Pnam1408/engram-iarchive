"""Canonical storage-node signing primitives."""

from engram.processing.storage.nodes.signing.canonical import (
    canonical_json_bytes,
    encode_bytes,
    encode_sha256_hex,
    encode_string,
    encode_uint64,
)
from engram.processing.storage.nodes.signing.ed25519 import (
    Ed25519NodeSigner,
    verify_node_signature,
)
from engram.processing.storage.nodes.signing.payloads import (
    STORAGE_ACK_DOMAIN,
    STORAGE_CHALLENGE_RESPONSE_DOMAIN,
    ChallengeResponseSigningFields,
    StorageAckSigningFields,
    canonical_challenge_response_payload,
    canonical_storage_ack_payload,
)

__all__ = [
    "canonical_json_bytes",
    "encode_bytes",
    "encode_string",
    "encode_uint64",
    "encode_sha256_hex",
    "Ed25519NodeSigner",
    "verify_node_signature",
    "STORAGE_ACK_DOMAIN",
    "STORAGE_CHALLENGE_RESPONSE_DOMAIN",
    "canonical_storage_ack_payload",
    "canonical_challenge_response_payload",
]
