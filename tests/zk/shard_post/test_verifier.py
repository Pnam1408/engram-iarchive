from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess

import pytest

from engram.challenge.models import ChallengeResponse, StorageChallenge
from engram.zk.shard_post.artifacts import CircuitArtifactManager, CircuitArtifactRole
from engram.zk.shard_post.models import (
    CircuitArtifactId,
    CircuitArtifactManifest,
    CircuitSetupType,
    ShardPoStCircuitConfig,
)
from engram.zk.shard_post.verifier import (
    ShardPoStVerifier,
    ShardPoStVerifierError,
    ShardPoStVerifierToolchain,
)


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
        bundle / "compile/engram_shard_post_main_js/generate_witness.js", b"generator"
    )
    _write(bundle / "compile/engram_shard_post_main.sym", b"symbols")
    proving_hash = _write(bundle / "groth16/proving_key.zkey", b"proving key")
    verification_hash = _write(
        bundle / "groth16/verification_key.json", b'{"protocol":"groth16"}'
    )
    manifest = CircuitArtifactManifest(
        artifact_id=CircuitArtifactId(
            circuit.circuit_id, source_hash, r1cs_hash, "setup-1"
        ),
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
    return circuit


def _challenge():
    return StorageChallenge(
        challenge_id="challenge-1",
        node_id="node-1",
        generation_id="generation-1",
        global_root="123",
        epoch=7,
        block_id="block-9",
        shard_index=1,
        chunk_index=2,
        issued_at=1_800_000_000_000,
    )


def _response(**overrides):
    values = dict(
        node_id="node-1",
        challenge_id="challenge-1",
        generation_id="generation-1",
        shard_index=1,
        chunk_index=2,
        public_inputs={"globalRoot": "123", "shardIndex": "1", "chunkIndex": "2"},
        proof={
            "protocol": "groth16",
            "curve": "bn128",
            "pi_a": ["1", "2", "1"],
            "pi_b": [["3", "4"], ["5", "6"], ["1", "0"]],
            "pi_c": ["7", "8", "1"],
        },
        issued_at=1_800_000_000_100,
        signature=b"signature",
    )
    values.update(overrides)
    return ChallengeResponse(**values)


def _verifier(tmp_path, monkeypatch, output="snarkJS: OK!"):
    circuit = _bundle(tmp_path / "artifacts")
    manager = CircuitArtifactManager(
        tmp_path / "artifacts", role=CircuitArtifactRole.VERIFIER
    )
    calls = []

    def runner(command, **kwargs):
        calls.append(command)
        vk = Path(command[-3])
        public = json.loads(Path(command[-2]).read_text())
        proof = json.loads(Path(command[-1]).read_text())
        assert vk.is_file()
        assert public == ["123", "1", "2"]
        assert proof["protocol"] == "groth16"
        return subprocess.CompletedProcess(command, 0, output, "")

    verifier = ShardPoStVerifier(
        manager,
        circuit=circuit,
        setup_id="setup-1",
        toolchain=ShardPoStVerifierToolchain(node_modules=tmp_path / "node_modules"),
        runner=runner,
        work_root=tmp_path / "work",
    )
    return verifier, calls


def test_verifier_accepts_valid_proof_and_uses_verification_key(tmp_path, monkeypatch):
    verifier, calls = _verifier(tmp_path, monkeypatch)
    assert verifier.verify(_challenge(), _response()) is True
    assert len(calls) == 1
    assert calls[0][1:3] == ["groth16", "verify"]
    assert list((tmp_path / "work").iterdir()) == []


def test_verifier_returns_false_for_cryptographically_invalid_proof(
    tmp_path, monkeypatch
):
    verifier, _ = _verifier(tmp_path, monkeypatch, output="snarkJS: Invalid proof")
    assert verifier.verify(_challenge(), _response()) is False


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"chunk_index": 1}, "chunk_index"),
        ({"node_id": "other-node"}, "node_id"),
        (
            {
                "public_inputs": {
                    "globalRoot": "124",
                    "shardIndex": "1",
                    "chunkIndex": "2",
                }
            },
            "public inputs",
        ),
    ],
)
def test_verifier_rejects_response_not_bound_to_challenge(
    tmp_path, monkeypatch, overrides, message
):
    verifier, calls = _verifier(tmp_path, monkeypatch)
    with pytest.raises(ShardPoStVerifierError, match=message):
        verifier.verify(_challenge(), _response(**overrides))
    assert calls == []


def test_verifier_rejects_noncanonical_public_input(tmp_path, monkeypatch):
    verifier, calls = _verifier(tmp_path, monkeypatch)
    response = _response(
        public_inputs={"globalRoot": "0123", "shardIndex": "1", "chunkIndex": "2"}
    )
    with pytest.raises(ShardPoStVerifierError, match="canonical decimal"):
        verifier.verify(_challenge(), response)
    assert calls == []


def test_verifier_requires_verifier_role(tmp_path):
    manager = CircuitArtifactManager(tmp_path, role=CircuitArtifactRole.PROVER)
    circuit = ShardPoStCircuitConfig(3, 100, 4, 2, 2)
    with pytest.raises(ValueError, match="VERIFIER"):
        ShardPoStVerifier(manager, circuit=circuit, setup_id="setup-1")
