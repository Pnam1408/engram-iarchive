from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from engram.zk.shard_post.builder import (
    CircuitArtifactBuildError,
    CircuitArtifactBuilder,
)
from engram.zk.shard_post.models import ShardPoStCircuitConfig
from engram.zk.shard_post.powers_of_tau import (
    PowersOfTauIntegrityError,
    PowersOfTauManifest,
    PowersOfTauRegistry,
)


def _ptau_manifest(content: bytes, *, power: int = 16) -> PowersOfTauManifest:
    return PowersOfTauManifest(
        ceremony_id="snarkjs-public-pot-bn128-16",
        curve="bn128",
        power=power,
        file_name="powersOfTau28_hez_final_16.ptau",
        sha256=hashlib.sha256(content).hexdigest(),
        source_repository="iden3/snarkjs",
        source_url="https://github.com/iden3/snarkjs",
    )


def _config() -> ShardPoStCircuitConfig:
    return ShardPoStCircuitConfig(3, 100, 4, 2, 2)


def test_powers_of_tau_registry_resolves_and_checks_hash(tmp_path):
    content = b"public ceremony file"
    (tmp_path / "powersOfTau28_hez_final_16.ptau").write_bytes(content)
    manifest = _ptau_manifest(content)
    resolved = PowersOfTauRegistry(tmp_path).resolve(manifest)
    assert resolved.path.read_bytes() == content
    (tmp_path / manifest.file_name).write_bytes(b"tampered")
    with pytest.raises(PowersOfTauIntegrityError):
        PowersOfTauRegistry(tmp_path).resolve(manifest)


def test_powers_of_tau_rejects_path_traversal():
    with pytest.raises(ValueError):
        PowersOfTauManifest(
            ceremony_id="x", curve="bn128", power=16, file_name="../bad.ptau",
            sha256=hashlib.sha256(b"x").hexdigest(),
            source_repository="repo", source_url="https://example.invalid/file",
        )


def test_builder_generates_single_self_contained_circom_source(tmp_path):
    template = tmp_path / "engram_shard_post.circom"
    template.write_text("pragma circom 2.0.0;\ntemplate EngramShardPoSt(a,b,c,d,e) {}\n")
    builder = CircuitArtifactBuilder(
        artifact_root=tmp_path / "artifacts",
        template_path=template,
        powers_of_tau_registry=PowersOfTauRegistry(tmp_path / "ptau"),
    )
    source = template.read_text() + "\n" + builder._main_declaration(_config())
    assert "EngramShardPoSt(3, 100, 4, 2, 2)" in source
    assert 'public [globalRoot, shardIndex, chunkIndex]' in source
    assert 'include "./engram_shard_post.circom"' not in source


def test_constraint_parser():
    assert CircuitArtifactBuilder._parse_constraints("# of Constraints: 65,536") == 65536
    with pytest.raises(CircuitArtifactBuildError):
        CircuitArtifactBuilder._parse_constraints("no constraint information")


def test_builder_fails_closed_when_ptau_is_missing(tmp_path):
    template = tmp_path / "template.circom"
    template.write_text("pragma circom 2.0.0;\n")
    content = b"missing"
    builder = CircuitArtifactBuilder(
        artifact_root=tmp_path / "artifacts",
        template_path=template,
        powers_of_tau_registry=PowersOfTauRegistry(tmp_path / "ptau"),
    )
    with pytest.raises(Exception):
        builder.build(_config(), setup_id="dev-1", powers_of_tau=_ptau_manifest(content))
    assert not (tmp_path / "artifacts" / _config().circuit_id / "dev-1").exists()
