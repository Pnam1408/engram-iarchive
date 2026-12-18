from pathlib import Path

from engram.zk.shard_post import (
    CircuitArtifactBuilder,
    CircuitBuildToolchain,
    PowersOfTauManifest,
    PowersOfTauRegistry,
    ShardPoStCircuitConfig,
)


def main() -> None:

    root = Path("./")
    node_modules = root / "node_modules"

    ptau_manifest = PowersOfTauManifest(
        ceremony_id="circominfo-bn128-pot16",
        curve="bn128",
        power=16,
        file_name="powersOfTau28_hez_final_16.ptau",
        sha256="1c401abb57c9ce531370f3015c3e75c0892e0f32b8b1e94ace0f6682d9695922",
        source_repository="circom.info prepared BN128 ceremony",
        source_url="https://circom.info/powersOfTau28_hez_final_16.ptau",
    )

    circuit = ShardPoStCircuitConfig(
        n_shards=3,
        shard_bytes_len=4096,
        n_chunks=133,
        chunk_depth=8,
        shard_depth=2,
    )

    builder = CircuitArtifactBuilder(
        artifact_root="artifacts/shard_post",
        template_path=root / "engram_shard_post.circom",
        powers_of_tau_registry=PowersOfTauRegistry(root / "ceremony"),
        toolchain=CircuitBuildToolchain(
            node_modules=node_modules,
            compiler_version="2.2.3",
            circomlib_version="2.0.5",
            snarkjs_version="0.7.6",
        ),
    )

    result = builder.build(
        circuit,
        setup_id="dev-circominfo-pot16-001",
        powers_of_tau=ptau_manifest,
    )

    print("Bundle:", result.bundle_dir)
    print("Constraints:", result.constraints)


if __name__ == "__main__":
    main()
