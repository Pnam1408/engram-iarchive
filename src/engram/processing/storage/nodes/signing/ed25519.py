"""Ed25519 implementation of the storage-node signing contract."""

from __future__ import annotations

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

ED25519_PRIVATE_KEY_SIZE = 32
ED25519_PUBLIC_KEY_SIZE = 32
ED25519_SIGNATURE_SIZE = 64


class Ed25519NodeSigner:
    """Node-local Ed25519 signer; private key material never leaves this object."""

    def __init__(self, private_key: Ed25519PrivateKey) -> None:
        if not isinstance(private_key, Ed25519PrivateKey):
            raise TypeError("private_key must be an Ed25519PrivateKey")
        self._private_key = private_key

    @classmethod
    def generate(cls) -> "Ed25519NodeSigner":
        return cls(Ed25519PrivateKey.generate())

    @classmethod
    def from_private_bytes(cls, private_key: bytes) -> "Ed25519NodeSigner":
        if not isinstance(private_key, bytes):
            raise TypeError("private_key must be bytes")
        if len(private_key) != ED25519_PRIVATE_KEY_SIZE:
            raise ValueError("Ed25519 private key must contain exactly 32 bytes")
        return cls(Ed25519PrivateKey.from_private_bytes(private_key))

    @property
    def public_key(self) -> bytes:
        return self._private_key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )

    def sign(self, payload: bytes) -> bytes:
        if not isinstance(payload, bytes):
            raise TypeError("payload must be bytes")
        return self._private_key.sign(payload)


def verify_node_signature(
    public_key: bytes,
    payload: bytes,
    signature: bytes,
) -> bool:
    """Verify an Ed25519 node signature; malformed inputs return False."""
    if not all(isinstance(value, bytes) for value in (public_key, payload, signature)):
        return False
    if len(public_key) != ED25519_PUBLIC_KEY_SIZE:
        return False
    if len(signature) != ED25519_SIGNATURE_SIZE:
        return False
    try:
        Ed25519PublicKey.from_public_bytes(public_key).verify(signature, payload)
    except (ValueError, InvalidSignature):
        return False
    return True
