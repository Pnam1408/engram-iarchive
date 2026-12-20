from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess

import pytest

from engram.zk.shard_post.artifacts import (
    CircuitArtifactManager,
    CircuitArtifactRole,
)
from engram.zk.shard_post.models import (
    CircuitArtifactId,
    CircuitArtifactManifest,
    CircuitSetupType,
    ShardPoStCircuitConfig,
)
from engram.zk.shard_post.prover import (
    ShardPoStProver,
    ShardPoStProverError,
    ShardPoStProverToolchain,
)
from engram.zk.shard_post.witness import ShardPoStWitness


def _write(path: Path, content: bytes) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return hashlib.sha256(content).hexdigest()


def _bundle(root: Path):
    circuit = ShardPoStCircuitConfig(3, 100, 4, 2, 2)
    bundle = root / circuit.circuit_id / "setup-1"
    source_hash = _write(bundle / "source/engram_shard_post_main.circom", b"source")
    r1cs_hash = _write(bundle / "compile/engram_shard_post_main.r1cs", b"r1cs")
    wasm_hash = _write(
        bundle / "compile/engram_shard_post_main_js/engram_shard_post_main.wasm",
        b"wasm",
    )
    generator_hash = _write(
        bundle / "compile/engram_shard_post_main_js/generate_witness.js",
        b"// generated witness calculator",
    )
    _write(bundle / "compile/engram_shard_post_main.sym", b"symbols")
    proving_hash = _write(bundle / "groth16/proving_key.zkey", b"proving key")
    verification_hash = _write(
        bundle / "groth16/verification_key.json", b'{"protocol":"groth16"}'
    )
    artifact_id = CircuitArtifactId(
        circuit_id=circuit.circuit_id,
        source_hash=source_hash,
        r1cs_hash=r1cs_hash,
        setup_id="setup-1",
    )
    manifest = CircuitArtifactManifest(
        artifact_id=artifact_id,
        circuit=circuit,
        compiler_version="2.2.3",
        circomlib_version="2.0.5",
        snarkjs_version="0.7.6",
        wasm_hash=wasm_hash,
        symbols_hash=hashlib.sha256(b"symbols").hexdigest(),
        witness_generator_hash=generator_hash,
        proving_key_hash=proving_hash,
        verification_key_hash=verification_hash,
        powers_of_tau_hash=hashlib.sha256(b"ptau").hexdigest(),
        setup_type=CircuitSetupType.DEVELOPMENT,
        created_at=1_800_000_000_000,
    )
    (bundle / "manifest.json").write_text(
        json.dumps(manifest.to_dict()), encoding="utf-8"
    )
    return circuit, bundle


def _witness(circuit: ShardPoStCircuitConfig) -> ShardPoStWitness:
    return ShardPoStWitness(
        generation_id="generation-1",
        challenge_id="challenge-1",
        global_root=123,
        shard_index=1,
        chunk_index=2,
        chunk_value=456,
        chunk_path=(11, 12),
        shard_path=(21, 22),
        chunk_length=31,
        circuit=circuit,
    )


def _proof_json() -> dict[str, object]:
    return {
        "protocol": "groth16",
        "curve": "bn128",
        "pi_a": ["1", "2", "1"],
        "pi_b": [["3", "4"], ["5", "6"], ["1", "0"]],
        "pi_c": ["7", "8", "1"],
    }


def _fake_run(public_signals: list[str], calls: list[list[str]]):
    def run(command: list[str], *, cwd: Path):
        calls.append(command)
        if command[0] == "node":
            Path(command[-1]).write_bytes(b"fake witness")
        elif command[0] == "snarkjs" and command[1:3] == ["groth16", "prove"]:
            Path(command[-2]).write_text(json.dumps(_proof_json()), encoding="utf-8")
            Path(command[-1]).write_text(json.dumps(public_signals), encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, "", "")

    return run


def test_prover_generates_result_and_checks_witness_and_public_signals(tmp_path, monkeypatch):
    circuit, _ = _bundle(tmp_path / "artifacts")
    manager = CircuitArtifactManager(
        tmp_path / "artifacts", role=CircuitArtifactRole.PROVER
    )
    prover = ShardPoStProver(
        manager,
        setup_id="setup-1",
        toolchain=ShardPoStProverToolchain(node_modules=tmp_path / "node_modules"),
        work_root=tmp_path / "work",
    )
    calls: list[list[str]] = []
    monkeypatch.setattr(prover, "_run", _fake_run(["123", "1", "2"], calls))

    result = prover.prove(_witness(circuit))

    assert result.generation_id == "generation-1"
    assert result.challenge_id == "challenge-1"
    assert result.public_inputs.to_snarkjs_signals() == ["123", "1", "2"]
    assert result.proof.to_mapping() == _proof_json()
    assert [command[1:3] for command in calls] == [
        [str(manager.resolve(circuit, setup_id="setup-1").paths.witness_generator),
         str(manager.resolve(circuit, setup_id="setup-1").paths.wasm)],
        ["wtns", "check"],
        ["groth16", "prove"],
    ]
    assert list((tmp_path / "work").iterdir()) == []


def test_prover_rejects_public_signals_not_matching_witness(tmp_path, monkeypatch):
    circuit, _ = _bundle(tmp_path / "artifacts")
    manager = CircuitArtifactManager(
        tmp_path / "artifacts", role=CircuitArtifactRole.PROVER
    )
    prover = ShardPoStProver(manager, setup_id="setup-1")
    calls: list[list[str]] = []
    monkeypatch.setattr(prover, "_run", _fake_run(["123", "0", "2"], calls))

    with pytest.raises(ShardPoStProverError, match="public signals"):
        prover.prove(_witness(circuit))


def test_prover_rejects_witness_path_depth_mismatch(tmp_path, monkeypatch):
    circuit, _ = _bundle(tmp_path / "artifacts")
    manager = CircuitArtifactManager(
        tmp_path / "artifacts", role=CircuitArtifactRole.PROVER
    )
    prover = ShardPoStProver(manager, setup_id="setup-1")
    calls: list[list[str]] = []
    monkeypatch.setattr(prover, "_run", _fake_run(["123", "1", "2"], calls))
    invalid = ShardPoStWitness(
        generation_id="generation-1", challenge_id="challenge-1",
        global_root=123, shard_index=1, chunk_index=2, chunk_value=456,
        chunk_path=(11,), shard_path=(21, 22), chunk_length=31, circuit=circuit,
    )

    with pytest.raises(ShardPoStProverError, match="chunk_path depth"):
        prover.prove(invalid)
    assert calls == []


def test_prover_requires_prover_role_artifact_manager(tmp_path):
    manager = CircuitArtifactManager(
        tmp_path, role=CircuitArtifactRole.VERIFIER
    )
    with pytest.raises(ValueError, match="PROVER"):
        ShardPoStProver(manager, setup_id="setup-1")
