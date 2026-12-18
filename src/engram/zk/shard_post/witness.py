"""Build Circom-compatible witnesses from bytes held by a storage node."""

from __future__ import annotations

from dataclasses import dataclass

from engram.challenge.models import StorageChallengeEnvelope
from engram.commitment.shard_merkle.hashing import CHUNK_BYTES
from engram.commitment.shard_merkle.global_tree import (
    ShardRootProof,
    verify_shard_root_proof,
)
from engram.commitment.shard_merkle.tree import (
    ChunkMerkleProof,
    build_shard_tree,
    verify_chunk_proof,
)
from engram.processing.exceptions import ProcessingError


class ShardPoStWitnessError(ProcessingError):
    """Base class for failures while constructing a shard PoSt witness."""


class ShardPoStShardMismatchError(ShardPoStWitnessError):
    """The locally stored shard does not match the supplied commitment context."""


class ShardPoStCircuitConfigError(ShardPoStWitnessError):
    """The shard/generation dimensions cannot be represented by this circuit."""


@dataclass(frozen=True, slots=True)
class ShardPoStCircuitConfig:
    """Compile-time dimensions for one generation's EngramShardPoSt circuit."""

    n_shards: int
    shard_bytes_len: int
    n_chunks: int
    chunk_depth: int
    shard_depth: int

    def __post_init__(self) -> None:
        if self.n_shards < 2:
            raise ShardPoStCircuitConfigError("circuit requires at least 2 shards")
        if self.shard_bytes_len <= CHUNK_BYTES:
            raise ShardPoStCircuitConfigError(
                f"circuit requires shard_bytes_len > {CHUNK_BYTES}"
            )
        if self.n_chunks < 2:
            raise ShardPoStCircuitConfigError("circuit requires at least 2 chunks")
        expected_chunks = (self.shard_bytes_len + CHUNK_BYTES - 1) // CHUNK_BYTES
        if self.n_chunks != expected_chunks:
            raise ShardPoStCircuitConfigError("n_chunks does not match shard byte length")
        if self.chunk_depth != (self.n_chunks - 1).bit_length():
            raise ShardPoStCircuitConfigError("chunk_depth is inconsistent")
        if self.shard_depth != (self.n_shards - 1).bit_length():
            raise ShardPoStCircuitConfigError("shard_depth is inconsistent")


@dataclass(frozen=True, slots=True)
class ShardPoStWitness:
    """Private witness plus public inputs and circuit dimensions.

    Integer values are kept as Python ints internally. ``to_circom_input``
    serializes field elements and indices as decimal strings, matching the
    existing Circom/snarkjs input convention.
    """

    generation_id: str
    challenge_id: str
    global_root: int
    shard_index: int
    chunk_index: int
    chunk_value: int
    chunk_path: tuple[int, ...]
    shard_path: tuple[int, ...]
    chunk_length: int
    circuit: ShardPoStCircuitConfig

    def to_circom_input(self) -> dict[str, object]:
        return {
            "globalRoot": str(self.global_root),
            "shardIndex": str(self.shard_index),
            "chunkIndex": str(self.chunk_index),
            "chunkValue": str(self.chunk_value),
            "chunkPath": [str(value) for value in self.chunk_path],
            "shardPath": [str(value) for value in self.shard_path],
        }


class ShardPoStWitnessBuilder:
    """Derive both Merkle paths from a shard read from local node storage.

    The global-tree path is supplied by the network in the challenge envelope;
    it is independently checked here. The inner chunk path is always rebuilt
    from the actual shard bytes, never accepted from the network.
    """

    @staticmethod
    def build(
        shard_data: bytes,
        envelope: StorageChallengeEnvelope,
    ) -> ShardPoStWitness:
        if not isinstance(shard_data, bytes):
            raise ShardPoStWitnessError("shard_data must be bytes")
        if not shard_data:
            raise ShardPoStWitnessError("shard_data must not be empty")
        if not isinstance(envelope, StorageChallengeEnvelope):
            raise ShardPoStWitnessError(
                "envelope must be a StorageChallengeEnvelope"
            )

        challenge = envelope.challenge
        context = envelope.commitment_context
        if len(shard_data) <= CHUNK_BYTES:
            raise ShardPoStCircuitConfigError(
                f"shard must contain more than {CHUNK_BYTES} bytes for this circuit"
            )
        if context.shard_count < 2:
            raise ShardPoStCircuitConfigError(
                "generation must contain at least 2 shards for this circuit"
            )

        try:
            tree = build_shard_tree(shard_data)
        except Exception as exc:
            raise ShardPoStWitnessError("failed to build local shard Merkle tree") from exc

        if tree.root != context.shard_root:
            raise ShardPoStShardMismatchError(
                "local shard Merkle root does not match the committed shard root"
            )
        if challenge.chunk_index >= tree.chunk_count:
            raise ShardPoStShardMismatchError(
                "challenge chunk_index is outside the locally stored shard"
            )

        chunk_proof = tree.proof(challenge.chunk_index)
        if not verify_chunk_proof(chunk_proof, context.shard_root):
            raise ShardPoStShardMismatchError(
                "locally generated chunk proof failed self-verification"
            )

        shard_proof = ShardRootProof(
            shard_index=context.shard_index,
            shard_count=context.shard_count,
            shard_root=context.shard_root,
            siblings=context.shard_path,
        )
        if not verify_shard_root_proof(shard_proof, context.global_root):
            raise ShardPoStShardMismatchError(
                "supplied shard path does not verify against the global root"
            )

        circuit = ShardPoStCircuitConfig(
            n_shards=context.shard_count,
            shard_bytes_len=len(shard_data),
            n_chunks=tree.chunk_count,
            chunk_depth=(tree.chunk_count - 1).bit_length(),
            shard_depth=(context.shard_count - 1).bit_length(),
        )
        witness = ShardPoStWitness(
            generation_id=challenge.generation_id,
            challenge_id=challenge.challenge_id,
            global_root=context.global_root,
            shard_index=challenge.shard_index,
            chunk_index=challenge.chunk_index,
            chunk_value=int.from_bytes(chunk_proof.chunk, byteorder="big"),
            chunk_path=chunk_proof.siblings,
            shard_path=context.shard_path,
            chunk_length=len(chunk_proof.chunk),
            circuit=circuit,
        )
        # Guard against accidental divergence between challenge and proof models.
        if chunk_proof.chunk_index != challenge.chunk_index:
            raise ShardPoStShardMismatchError("chunk proof index mismatch")
        if not isinstance(chunk_proof, ChunkMerkleProof):
            raise ShardPoStWitnessError("unexpected chunk proof type")
        return witness
