"""Canonical Merkle commitment for submitted encrypted chunks."""

from uuid import UUID

from engram.commitment.common import (
    ENCRYPTED_CHUNK_SET_LEAF,
    ENCRYPTED_CHUNK_SET_NODE,
    ENCRYPTED_CHUNK_SET_ROOT,
    encode_raw_bytes,
    encode_string,
    encode_u32,
    encode_uuid,
    hash_with_domain,
)

from .models import EncryptedChunkCommitmentEntry


class EncryptedChunkSetCanonicalizer:
    """Build a deterministic SHA-256 Merkle root for unique encrypted chunks."""

    @staticmethod
    def _encode_entry(entry: EncryptedChunkCommitmentEntry) -> bytes:
        if not isinstance(entry, EncryptedChunkCommitmentEntry):
            raise TypeError(
                "entries must contain EncryptedChunkCommitmentEntry instances"
            )

        return b"".join(
            (
                encode_string(entry.object_id),
                encode_uuid(UUID(entry.chunk_id)),
                encode_raw_bytes(entry.content_hash),
                encode_raw_bytes(entry.record_hash),
            )
        )

    @classmethod
    def hash_leaf(cls, entry: EncryptedChunkCommitmentEntry) -> bytes:
        return hash_with_domain(
            ENCRYPTED_CHUNK_SET_LEAF,
            cls._encode_entry(entry),
        )

    @staticmethod
    def hash_node(left: bytes, right: bytes) -> bytes:
        if type(left) is not bytes or len(left) != 32:
            raise ValueError("left must be a 32-byte hash")
        if type(right) is not bytes or len(right) != 32:
            raise ValueError("right must be a 32-byte hash")

        return hash_with_domain(
            ENCRYPTED_CHUNK_SET_NODE,
            left + right,
        )

    @classmethod
    def compute_root(
        cls,
        entries: tuple[EncryptedChunkCommitmentEntry, ...],
    ) -> bytes:
        if type(entries) is not tuple:
            raise TypeError("entries must be a tuple")

        if any(
            not isinstance(entry, EncryptedChunkCommitmentEntry) for entry in entries
        ):
            raise TypeError(
                "entries must contain EncryptedChunkCommitmentEntry instances"
            )

        if len(entries) > 0xFFFFFFFF:
            raise ValueError("entries count exceeds u32 maximum")

        object_ids = {entry.object_id for entry in entries}
        if len(object_ids) > 1:
            raise ValueError("all entries must belong to the same Object")

        chunk_ids = [entry.chunk_id for entry in entries]
        if len(chunk_ids) != len(set(chunk_ids)):
            raise ValueError("entries contain duplicate chunk_id")

        # Canonical ordering is independent of upload order and Delta order.
        ordered = tuple(sorted(entries, key=lambda entry: UUID(entry.chunk_id).bytes))

        count = len(ordered)

        if count == 0:
            return hash_with_domain(
                ENCRYPTED_CHUNK_SET_ROOT,
                encode_u32(0),
            )

        level = [cls.hash_leaf(entry) for entry in ordered]

        while len(level) > 1:
            next_level: list[bytes] = []

            for index in range(0, len(level), 2):
                left = level[index]
                right = level[index + 1] if index + 1 < len(level) else left
                next_level.append(cls.hash_node(left, right))

            level = next_level

        return hash_with_domain(
            ENCRYPTED_CHUNK_SET_ROOT,
            encode_u32(count) + level[0],
        )
