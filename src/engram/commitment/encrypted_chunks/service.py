"""Application-facing operations for encrypted chunk set commitments."""

from .canonicalizer import EncryptedChunkSetCanonicalizer
from .models import EncryptedChunkCommitmentEntry


class EncryptedChunkCommitmentService:
    def __init__(
        self,
        canonicalizer: EncryptedChunkSetCanonicalizer | None = None,
    ) -> None:
        self._canonicalizer = canonicalizer or EncryptedChunkSetCanonicalizer()

    def compute_root(
        self,
        entries: tuple[EncryptedChunkCommitmentEntry, ...],
    ) -> bytes:
        return self._canonicalizer.compute_root(entries)

    def verify_root(
        self,
        entries: tuple[EncryptedChunkCommitmentEntry, ...],
        expected_root: bytes,
    ) -> bool:
        if type(expected_root) is not bytes or len(expected_root) != 32:
            raise ValueError("expected_root must contain exactly 32 bytes")

        actual_root = self.compute_root(entries)
        return actual_root == expected_root
