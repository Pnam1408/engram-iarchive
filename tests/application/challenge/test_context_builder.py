from dataclasses import dataclass
from types import SimpleNamespace
from uuid import uuid4

import pytest

from engram.application.challenge import (
    ChallengeCommitmentIntegrityError,
    ChallengeCommitmentNotFoundError,
    ChallengeContextBuilder,
    ChallengeShardIndexError,
)
from engram.commitment.shard_merkle import global_tree as global_tree_module
from engram.metadata.physical.models import SHARD_COMMITMENT_PROTOCOL


def _fake_parent(left: int, right: int) -> int:
    return (left * 131 + right * 17 + 7) % (2**251)


def _fake_poseidon(a: int, b: int, c: int) -> int:
    return (a * 1000003 + b * 9176 + c * 37 + 11) % (2**251)


@pytest.fixture(autouse=True)
def fake_poseidon(monkeypatch):
    monkeypatch.setattr(global_tree_module, "hash_parent", _fake_parent)
    monkeypatch.setattr(global_tree_module, "poseidon_hash_3", _fake_poseidon)


@dataclass(frozen=True)
class _Bundle:
    commitment: object
    entries: tuple[object, ...]


class _MetadataService:
    def __init__(self, bundle):
        self.bundle = bundle
        self.validate_calls = []

    def validate(self, generation_id):
        self.validate_calls.append(generation_id)
        return True

    def get_bundle(self, generation_id):
        return self.bundle


def _make_bundle(generation_id=None, roots=(17, 29, 41, 53)):
    generation_id = generation_id or str(uuid4())
    tree = global_tree_module.build_global_tree(roots)
    commitment = SimpleNamespace(
        generation_id=generation_id,
        protocol=SHARD_COMMITMENT_PROTOCOL,
        shard_count=len(roots),
        global_root=tree.root.to_bytes(32, "big"),
    )
    entries = tuple(
        SimpleNamespace(
            generation_id=generation_id,
            shard_index=index,
            shard_root=root.to_bytes(32, "big"),
        )
        for index, root in enumerate(roots)
    )
    return generation_id, _Bundle(commitment, entries), tree


def test_context_builder_reconstructs_root_and_returns_shard_path():
    generation_id, bundle, expected_tree = _make_bundle()
    metadata = _MetadataService(bundle)

    context = ChallengeContextBuilder(metadata).build(generation_id, 2)

    assert metadata.validate_calls == [generation_id]
    assert context.generation_id == generation_id
    assert context.global_root == expected_tree.root
    assert context.shard_index == 2
    assert context.shard_count == 4
    assert context.shard_root == expected_tree.shard_roots[2]
    assert context.shard_path == expected_tree.proof(2).siblings
    assert context.protocol == SHARD_COMMITMENT_PROTOCOL


def test_context_builder_supports_odd_shard_count_and_duplicate_last():
    generation_id, bundle, expected_tree = _make_bundle(roots=(3, 5, 7, 11, 13))
    context = ChallengeContextBuilder(_MetadataService(bundle)).build(generation_id, 4)
    assert context.shard_path == expected_tree.proof(4).siblings


def test_context_builder_rejects_missing_bundle():
    generation_id = str(uuid4())
    with pytest.raises(ChallengeCommitmentNotFoundError):
        ChallengeContextBuilder(_MetadataService(None)).build(generation_id, 0)


def test_context_builder_rejects_out_of_range_shard_index():
    generation_id, bundle, _ = _make_bundle()
    with pytest.raises(ChallengeShardIndexError):
        ChallengeContextBuilder(_MetadataService(bundle)).build(generation_id, 4)


def test_context_builder_rejects_incomplete_or_reordered_entries():
    generation_id, bundle, _ = _make_bundle()
    malformed = _Bundle(bundle.commitment, bundle.entries[:-1])
    with pytest.raises(ChallengeCommitmentIntegrityError):
        ChallengeContextBuilder(_MetadataService(malformed)).build(generation_id, 0)

    malformed = _Bundle(bundle.commitment, tuple(reversed(bundle.entries)))
    with pytest.raises(ChallengeCommitmentIntegrityError):
        ChallengeContextBuilder(_MetadataService(malformed)).build(generation_id, 0)


def test_context_builder_rejects_global_root_mismatch():
    generation_id, bundle, _ = _make_bundle()
    bad_record = SimpleNamespace(
        generation_id=generation_id,
        protocol=bundle.commitment.protocol,
        shard_count=bundle.commitment.shard_count,
        global_root=(999).to_bytes(32, "big"),
    )
    malformed = _Bundle(bad_record, bundle.entries)
    with pytest.raises(ChallengeCommitmentIntegrityError):
        ChallengeContextBuilder(_MetadataService(malformed)).build(generation_id, 0)


def test_context_builder_rejects_foreign_generation_entry():
    generation_id, bundle, _ = _make_bundle()
    foreign = SimpleNamespace(
        generation_id=str(uuid4()),
        shard_index=1,
        shard_root=bundle.entries[1].shard_root,
    )
    malformed = _Bundle(bundle.commitment, (bundle.entries[0], foreign, *bundle.entries[2:]))
    with pytest.raises(ChallengeCommitmentIntegrityError):
        ChallengeContextBuilder(_MetadataService(malformed)).build(generation_id, 0)
