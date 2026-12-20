from pathlib import Path

from engram.zk.shard_post import (
    CircuitArtifactManager,
    CircuitArtifactRole,
    ShardPoStCircuitConfig,
    ShardPoStVerifier,
    ShardPoStVerifierToolchain,
)

circuit = ShardPoStCircuitConfig(
    n_shards=3,
    shard_bytes_len=4096,
    n_chunks=133,
    chunk_depth=8,
    shard_depth=2,
)

artifact_manager = CircuitArtifactManager(
    Path("artifacts/shard_post"),
    role=CircuitArtifactRole.VERIFIER,
)

verifier = ShardPoStVerifier(
    artifact_manager,
    circuit=circuit,
    setup_id="dev-circominfo-pot16-001",
    toolchain=ShardPoStVerifierToolchain(
        node_modules=Path("zk/node_modules"),
    ),
)

is_valid = verifier.verify(
    challenge,
    challenge_response,
)

print("Proof valid:", is_valid)
