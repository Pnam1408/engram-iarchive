from pathlib import Path
import subprocess

from engram.zk.shard_post import (
    CircuitArtifactManager,
    CircuitArtifactRole,
    ShardPoStProver,
    ShardPoStProverToolchain,
    ShardPoStWitnessBuilder,
)

from engram.commitment.shard_merkle import ShardCommitmentService

from engram.challenge import (
    StorageChallengeEnvelope,
    StorageChallenge,
    NodeCommitmentContext,
    ChallengeResponse,
)
from engram.zk.shard_post.models import ShardPoStCircuitConfig
from engram.zk.shard_post.verifier import ShardPoStVerifier, ShardPoStVerifierToolchain


def deterministic_shards(shard_count: int, shard_size: int) -> list[bytes]:
    return [
        bytes(
            (shard_index * 37 + offset * 13 + 7) % 256 for offset in range(shard_size)
        )
        for shard_index in range(shard_count)
    ]


def main() -> None:

    artifact_prover_manager = CircuitArtifactManager(
        "artifacts/shard_post",
        role=CircuitArtifactRole.PROVER,
    )

    prover = ShardPoStProver(
        artifact_prover_manager,
        setup_id="dev-circominfo-pot16-001",
        toolchain=ShardPoStProverToolchain(
            node_modules=Path("node_modules"),
        ),
    )

    shards = deterministic_shards(shard_count=3, shard_size=4096)

    commitment = ShardCommitmentService.build(
        shards
    )  # Build the commitment to ensure the shards are valid

    node_commitment_context = NodeCommitmentContext(
        generation_id="test-generation-id",
        global_root=commitment.global_tree.root,
        shard_root=commitment.shard_trees[1].root,
        shard_count=commitment.shard_count,
        shard_index=1,
        shard_path=commitment.global_tree.proof(1).siblings,
        protocol="test-protocol",
    )

    shard_data = shards[1]  # Use the second shard for this example

    storage_challenge = StorageChallenge(
        challenge_id="test-challenge-id",
        node_id="test-node-id",
        generation_id="test-generation-id",
        block_id="test-block-id",
        epoch=42,
        global_root=str(commitment.global_tree.root),
        shard_index=1,
        chunk_index=5,
        issued_at=1234567890,
    )

    challenge_envelope = StorageChallengeEnvelope(
        challenge=storage_challenge,
        commitment_context=node_commitment_context,
    )

    witness = ShardPoStWitnessBuilder.build(
        shard_data,
        challenge_envelope,
    )

    result = prover.prove(witness)

    print(result.public_inputs)
    print(result.proof)

    response = ChallengeResponse(
        node_id=storage_challenge.node_id,
        challenge_id=storage_challenge.challenge_id,
        generation_id=storage_challenge.generation_id,
        shard_index=storage_challenge.shard_index,
        chunk_index=storage_challenge.chunk_index,
        public_inputs=result.public_inputs.to_mapping(),
        proof=result.proof.to_mapping(),
        issued_at=storage_challenge.issued_at + 1,
        signature=b"test-signature",
    )

    assert response.node_id == storage_challenge.node_id
    assert response.challenge_id == storage_challenge.challenge_id
    assert response.generation_id == storage_challenge.generation_id
    assert response.shard_index == storage_challenge.shard_index
    assert response.chunk_index == storage_challenge.chunk_index

    assert response.public_inputs == {
        "globalRoot": storage_challenge.global_root,
        "shardIndex": str(storage_challenge.shard_index),
        "chunkIndex": str(storage_challenge.chunk_index),
    }

    assert response.proof == result.proof.to_mapping()

    print("ChallengeResponse binding: OK")

    circuit = ShardPoStCircuitConfig(
        n_shards=3,
        shard_bytes_len=4096,
        n_chunks=133,
        chunk_depth=8,
        shard_depth=2,
    )

    artifact_verifier_manager = CircuitArtifactManager(
        Path("artifacts/shard_post"),
        role=CircuitArtifactRole.VERIFIER,
    )

    def debug_runner(*args, **kwargs):
        try:
            result = subprocess.run(*args, **kwargs)
            print("snarkjs stdout:", result.stdout)
            print("snarkjs stderr:", result.stderr)
            return result
        except subprocess.CalledProcessError as exc:
            print("snarkjs return code:", exc.returncode)
            print("snarkjs stdout:", exc.stdout)
            print("snarkjs stderr:", exc.stderr)
            raise

    verifier = ShardPoStVerifier(
        artifact_verifier_manager,
        circuit=circuit,
        setup_id="dev-circominfo-pot16-001",
        toolchain=ShardPoStVerifierToolchain(
            node_modules=Path("node_modules"),
        ),
        runner=debug_runner,
    )

    is_valid = verifier.verify(
        storage_challenge,
        response,
    )

    if is_valid:
        print("Proof is valid.")
    else:
        print("Proof is invalid.")


if __name__ == "__main__":
    main()
