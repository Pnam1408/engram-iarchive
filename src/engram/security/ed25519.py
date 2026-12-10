from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PublicKey,
)

ED25519_PUBLIC_KEY_SIZE = 32
ED25519_SIGNATURE_SIZE = 64


def verify_ed25519_signature(
    public_key: bytes,
    payload: bytes,
    signature: bytes,
) -> bool:
    """
    Verify an Ed25519 signature.

    Returns False if the public key, payload, or signature is malformed,
    or if the signature is invalid.
    """
    if not isinstance(public_key, bytes):
        return False

    if not isinstance(payload, bytes):
        return False

    if not isinstance(signature, bytes):
        return False

    if len(public_key) != ED25519_PUBLIC_KEY_SIZE:
        return False

    if len(signature) != ED25519_SIGNATURE_SIZE:
        return False

    try:
        key = Ed25519PublicKey.from_public_bytes(public_key)
        key.verify(signature, payload)
    except (ValueError, InvalidSignature):
        return False

    return True
