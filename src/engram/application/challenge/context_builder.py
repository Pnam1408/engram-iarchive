"""Build node-facing commitment context from persisted Generation metadata."""

from __future__ import annotations

from typing import TYPE_CHECKING

from engram.commitment.shard_merkle import (
    build_global_tree,
    verify_shard_root_proof,
)
from engram.commitment.shard_merkle.hashing import FIELD_MODULUS

if TYPE_CHECKING:
    from engram.metadata.physical.services.shard_commitment_metadata import (
        ShardCommitmentMetadataService,
    )
from engram.challenge.models import NodeCommitmentContext


class ChallengeContextBuilderError(Exception):
    """Base error raised while preparing a node's commitment context."""


class ChallengeCommitmentNotFoundError(ChallengeContextBuilderError):
    """The Generation has no persisted shard commitment bundle."""


class ChallengeCommitmentIntegrityError(ChallengeContextBuilderError):
    """Persisted commitment metadata is structurally or cryptographically invalid."""


class ChallengeShardIndexError(ChallengeContextBuilderError, ValueError):
    """The requested shard index is outside the committed Generation."""


class ChallengeContextBuilder:
    """Reconstruct the Global Merkle Tree and produce one shard inclusion path.

    This service runs on the Network side. It reads only persisted commitment
    metadata; it never reads shard bytes or accesses a Storage Node.
    """

    def __init__(self, metadata_service: ShardCommitmentMetadataService) -> None:
        if metadata_service is None:
            raise TypeError("metadata_service is required")
        self._metadata = metadata_service

    def build(self, generation_id: str, shard_index: int) -> NodeCommitmentContext:
        if not isinstance(generation_id, str) or not generation_id.strip():
            raise ValueError("generation_id must be a non-empty string")
        if type(shard_index) is not int or shard_index < 0:
            raise ValueError("shard_index must be a non-negative int")

        try:
            bundle = self._metadata.get_bundle(generation_id)
        except Exception as exc:
            raise ChallengeCommitmentIntegrityError(
                f"Cannot load commitment metadata for Generation {generation_id}"
            ) from exc

        if bundle is None:
            raise ChallengeCommitmentNotFoundError(
                f"No shard commitment bundle for Generation {generation_id}"
            )

        try:
            self._metadata.validate(generation_id)
        except Exception as exc:
            raise ChallengeCommitmentIntegrityError(
                f"Cannot validate commitment metadata for Generation {generation_id}"
            ) from exc

        record = bundle.commitment
        entries = bundle.entries
        if record.generation_id != generation_id:
            raise ChallengeCommitmentIntegrityError(
                "Commitment record belongs to another Generation"
            )
        if not isinstance(record.protocol, str) or not record.protocol:
            raise ChallengeCommitmentIntegrityError(
                "Commitment protocol must be a non-empty string"
            )
        if record.shard_count != len(entries):
            raise ChallengeCommitmentIntegrityError(
                "Commitment entry count does not match shard_count"
            )
        if tuple(entry.shard_index for entry in entries) != tuple(
            range(record.shard_count)
        ):
            raise ChallengeCommitmentIntegrityError(
                "Commitment entries are not complete and ordered by shard_index"
            )
        if any(entry.generation_id != generation_id for entry in entries):
            raise ChallengeCommitmentIntegrityError(
                "Commitment entries contain a foreign Generation"
            )
        if not isinstance(record.global_root, bytes) or len(record.global_root) != 32:
            raise ChallengeCommitmentIntegrityError(
                "Persisted Global Root must be exactly 32 bytes"
            )
        if any(
            not isinstance(entry.shard_root, bytes) or len(entry.shard_root) != 32
            for entry in entries
        ):
            raise ChallengeCommitmentIntegrityError(
                "Every persisted Shard Root must be exactly 32 bytes"
            )
        if shard_index >= record.shard_count:
            raise ChallengeShardIndexError(
                f"shard_index {shard_index} is outside shard_count {record.shard_count}"
            )

        try:
            stored_global_root = int.from_bytes(record.global_root, "big")
            shard_roots = tuple(
                int.from_bytes(entry.shard_root, "big") for entry in entries
            )
            if not 0 <= stored_global_root < FIELD_MODULUS:
                raise ValueError("global_root is outside BN254 scalar field")
            if any(not 0 <= root < FIELD_MODULUS for root in shard_roots):
                raise ValueError("a shard_root is outside BN254 scalar field")

            global_tree = build_global_tree(shard_roots)
            if global_tree.shard_count != record.shard_count:
                raise ValueError("reconstructed shard count does not match metadata")
            if global_tree.root != stored_global_root:
                raise ValueError(
                    "reconstructed Global Root does not match persisted Global Root"
                )

            proof = global_tree.proof(shard_index)
            if proof.shard_root != shard_roots[shard_index]:
                raise ValueError("generated proof contains an unexpected shard root")
            if not verify_shard_root_proof(proof, stored_global_root):
                raise ValueError("generated shard inclusion proof failed verification")
        except ChallengeContextBuilderError:
            raise
        except Exception as exc:
            raise ChallengeCommitmentIntegrityError(
                f"Cannot reconstruct Global Merkle Tree for Generation {generation_id}"
            ) from exc

        return NodeCommitmentContext(
            generation_id=generation_id,
            global_root=stored_global_root,
            shard_index=shard_index,
            shard_count=record.shard_count,
            shard_root=proof.shard_root,
            shard_path=proof.siblings,
            protocol=record.protocol,
        )
