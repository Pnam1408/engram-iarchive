from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from engram.processing.exceptions import InvalidArtifactError
from engram.zk.shard_post.artifacts import (
    CircuitArtifactAmbiguousError,
    CircuitArtifactIntegrityError,
    CircuitArtifactManager,
    CircuitArtifactNotFoundError,
    CircuitArtifactRole,
)
from engram.zk.shard_post.models import (
    CircuitArtifactId,
    CircuitArtifactManifest,
    CircuitSetupType,
    ShardPoStCircuitConfig,
    ShardPoStPublicInputs,
)


def _config() -> ShardPoStCircuitConfig:
    return ShardPoStCircuitConfig(
        n_shards=3,
        shard_bytes_len=100,
        n_chunks=4,
        chunk_depth=2,
        shard_depth=2,
    )


def _write(path: Path, content: bytes) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return hashlib.sha256(content).hexdigest()


def _bundle(root: Path, setup_id: str = "dev-setup-1"):
    config = _config()
    bundle = root / config.circuit_id / setup_id
    source_hash = _write(bundle / "source/engram_shard_post_main.circom", b"circuit source")
    r1cs_hash = _write(bundle / "compile/engram_shard_post_main.r1cs", b"r1cs")
    wasm_hash = _write(bundle / "compile/engram_shard_post_main_js/engram_shard_post_main.wasm", b"wasm")
    witness_generator_hash = _write(bundle / "compile/engram_shard_post_main_js/generate_witness.js", b"// witness generator")
    _write(bundle / "compile/engram_shard_post_main.sym", b"symbols")
    proving_hash = _write(bundle / "groth16/proving_key.zkey", b"proving key")
    verification_hash = _write(
        bundle / "groth16/verification_key.json", b'{"protocol":"groth16"}'
    )
    artifact_id = CircuitArtifactId(
        circuit_id=config.circuit_id,
        source_hash=source_hash,
        r1cs_hash=r1cs_hash,
        setup_id=setup_id,
    )
    manifest = CircuitArtifactManifest(
        artifact_id=artifact_id,
        circuit=config,
        compiler_version="2.2.3",
        circomlib_version="2.0.5",
        snarkjs_version="0.7.6",
        wasm_hash=wasm_hash,
        proving_key_hash=proving_hash,
        verification_key_hash=verification_hash,
        powers_of_tau_hash=hashlib.sha256(b"ptau").hexdigest(),
        setup_type=CircuitSetupType.DEVELOPMENT,
        created_at=1_800_000_000_000,
        symbols_hash=hashlib.sha256(b"symbols").hexdigest(),
        witness_generator_hash=witness_generator_hash,
    )
    (bundle / "manifest.json").write_text(
        json.dumps(manifest.to_dict()), encoding="utf-8"
    )
    return config, artifact_id, manifest, bundle


def test_circuit_config_is_deterministic_and_dimension_checked():
    config = _config()
    assert config.circuit_id == _config().circuit_id
    assert config.circuit_id.startswith("engram-shard-post-v1-")
    with pytest.raises(InvalidArtifactError):
        ShardPoStCircuitConfig(3, 100, 3, 2, 2)


def test_manifest_round_trip(tmp_path):
    _, _, manifest, _ = _bundle(tmp_path)
    assert CircuitArtifactManifest.from_dict(manifest.to_dict()) == manifest


def test_public_signal_order_and_mapping():
    public = ShardPoStPublicInputs(123, 2, 3)
    assert public.to_snarkjs_signals() == ["123", "2", "3"]
    assert public.to_mapping() == {
        "globalRoot": "123",
        "shardIndex": "2",
        "chunkIndex": "3",
    }
    assert ShardPoStPublicInputs.from_snarkjs_signals(["123", "2", "3"]) == public


def test_public_signals_reject_wrong_shape_and_non_decimal():
    with pytest.raises(InvalidArtifactError):
        ShardPoStPublicInputs.from_snarkjs_signals(["1", "2"])
    with pytest.raises(InvalidArtifactError):
        ShardPoStPublicInputs.from_snarkjs_signals(["1", "-2", "3"])


def test_prover_manager_resolves_exact_bundle_and_checks_hashes(tmp_path):
    config, artifact_id, manifest, bundle = _bundle(tmp_path)
    manager = CircuitArtifactManager(tmp_path, role=CircuitArtifactRole.PROVER)
    resolved = manager.resolve(config, setup_id=artifact_id.setup_id)
    assert resolved.manifest == manifest
    assert resolved.paths.wasm.is_file()
    assert resolved.paths.proving_key.is_file()
    assert resolved.paths.verification_key.is_file()


def test_verifier_manager_only_requires_verification_key(tmp_path):
    config, artifact_id, manifest, bundle = _bundle(tmp_path)
    (bundle / "compile/engram_shard_post_main_js/engram_shard_post_main.wasm").unlink()
    (bundle / "compile/engram_shard_post_main_js/generate_witness.js").unlink()
    (bundle / "groth16/proving_key.zkey").unlink()
    manager = CircuitArtifactManager(tmp_path, role=CircuitArtifactRole.VERIFIER)
    assert manager.resolve_by_id(artifact_id).manifest == manifest


def test_missing_required_prover_artifact_is_rejected(tmp_path):
    config, artifact_id, _, bundle = _bundle(tmp_path)
    (bundle / "groth16/proving_key.zkey").unlink()
    manager = CircuitArtifactManager(tmp_path, role=CircuitArtifactRole.PROVER)
    with pytest.raises(CircuitArtifactIntegrityError):
        manager.resolve_by_id(artifact_id)


def test_hash_mismatch_is_rejected(tmp_path):
    config, artifact_id, _, bundle = _bundle(tmp_path)
    (bundle / "compile/engram_shard_post_main_js/engram_shard_post_main.wasm").write_bytes(b"tampered")
    manager = CircuitArtifactManager(tmp_path, role=CircuitArtifactRole.PROVER)
    with pytest.raises(CircuitArtifactIntegrityError, match="wasm_hash"):
        manager.resolve_by_id(artifact_id)


def test_multiple_setups_require_explicit_selection(tmp_path):
    config, artifact_id, _, _ = _bundle(tmp_path, "setup-a")
    _bundle(tmp_path, "setup-b")
    manager = CircuitArtifactManager(tmp_path, role=CircuitArtifactRole.PROVER)
    with pytest.raises(CircuitArtifactAmbiguousError):
        manager.resolve(config)
    assert manager.resolve(config, setup_id="setup-a").manifest.artifact_id == artifact_id


def test_unknown_circuit_is_not_found(tmp_path):
    manager = CircuitArtifactManager(tmp_path, role=CircuitArtifactRole.PROVER)
    with pytest.raises(CircuitArtifactNotFoundError):
        manager.resolve(_config())


def test_bundle_symlinks_are_rejected(tmp_path):
    config, artifact_id, _, bundle = _bundle(tmp_path)
    link = bundle / "compile/engram_shard_post_main_js/linked.wasm"
    link.symlink_to(bundle / "compile/engram_shard_post_main_js/engram_shard_post_main.wasm")
    manager = CircuitArtifactManager(tmp_path, role=CircuitArtifactRole.PROVER)
    with pytest.raises(CircuitArtifactIntegrityError, match="symlink"):
        manager.resolve_by_id(artifact_id)


def test_builder_role_checks_source_and_r1cs_hashes(tmp_path):
    config, artifact_id, _, bundle = _bundle(tmp_path)
    manager = CircuitArtifactManager(tmp_path, role=CircuitArtifactRole.BUILDER)
    manager.resolve_by_id(artifact_id)
    (bundle / "compile/engram_shard_post_main.r1cs").write_bytes(b"tampered r1cs")
    with pytest.raises(CircuitArtifactIntegrityError, match="r1cs_hash"):
        manager.resolve_by_id(artifact_id)


def test_manifest_rejects_wrong_public_signal_order(tmp_path):
    _, _, manifest, _ = _bundle(tmp_path)
    data = manifest.to_dict()
    data["public_input_names"] = ["shardIndex", "globalRoot", "chunkIndex"]
    with pytest.raises(InvalidArtifactError):
        CircuitArtifactManifest.from_dict(data)


def test_groth16_proof_round_trip():
    from engram.zk.shard_post.models import Groth16Proof, ShardPoStProofResult

    proof = Groth16Proof(
        pi_a=("1", "2", "1"),
        pi_b=(("3", "4"), ("5", "6"), ("1", "0")),
        pi_c=("7", "8", "1"),
    )
    parsed = Groth16Proof.from_snarkjs_dict(proof.to_mapping())
    assert parsed == proof
    config = _config()
    artifact_id = CircuitArtifactId(
        config.circuit_id,
        hashlib.sha256(b"source").hexdigest(),
        hashlib.sha256(b"r1cs").hexdigest(),
        "setup-1",
    )
    result = ShardPoStProofResult(
        generation_id="generation-1",
        challenge_id="challenge-1",
        artifact_id=artifact_id,
        public_inputs=ShardPoStPublicInputs(123, 1, 2),
        proof=proof,
    )
    fields = result.to_challenge_response_fields()
    assert fields["public_inputs"] == {
        "globalRoot": "123", "shardIndex": "1", "chunkIndex": "2"
    }
    assert fields["proof"] == proof.to_mapping()


def test_witness_generator_hash_is_checked_for_prover_role(tmp_path):
    config, artifact_id, manifest, bundle = _bundle(tmp_path)
    manager = CircuitArtifactManager(tmp_path, role=CircuitArtifactRole.PROVER)
    assert manager.resolve_by_id(artifact_id).paths.witness_generator.is_file()
    (bundle / "compile/engram_shard_post_main_js/generate_witness.js").write_bytes(
        b"tampered witness generator"
    )
    with pytest.raises(CircuitArtifactIntegrityError, match="witness_generator_hash"):
        manager.resolve_by_id(artifact_id)
