from uuid import uuid4

import pytest

from engram.challenge.models import (
    NodeCommitmentContext,
    StorageChallenge,
    StorageChallengeEnvelope,
)
from engram.commitment.shard_merkle.hashing import FIELD_MODULUS
from engram.processing.exceptions import InvalidArtifactError


def make_challenge(**overrides):
    values = {
        "challenge_id": str(uuid4()),
        "node_id": "node-1",
        "generation_id": str(uuid4()),
        "global_root": "123456789",
        "epoch": 7,
        "block_id": "block-7",
        "shard_index": 1,
        "chunk_index": 3,
        "issued_at": 1_800_000_000_000,
    }
    values.update(overrides)
    return StorageChallenge(**values)


def make_context(challenge, **overrides):
    values = {
        "generation_id": challenge.generation_id,
        "global_root": int(challenge.global_root),
        "shard_index": challenge.shard_index,
        "shard_count": 4,
        "shard_root": 987654321,
        "shard_path": (111, 222),
        "protocol": "ENGRAM-SHARD-MERKLE/1",
    }
    values.update(overrides)
    return NodeCommitmentContext(**values)


def test_challenge_accepts_canonical_decimal_field_root():
    challenge = make_challenge()
    assert challenge.global_root == "123456789"


@pytest.mark.parametrize("root", ["", "abc", "01", str(FIELD_MODULUS), "-1"])
def test_challenge_rejects_noncanonical_or_out_of_field_global_root(root):
    with pytest.raises(InvalidArtifactError):
        make_challenge(global_root=root)


def test_node_commitment_context_and_envelope_are_consistent():
    challenge = make_challenge()
    context = make_context(challenge)
    envelope = StorageChallengeEnvelope(challenge, context)
    assert envelope.challenge is challenge
    assert envelope.commitment_context is context


@pytest.mark.parametrize(
    "override",
    [
        {"generation_id": str(uuid4())},
        {"global_root": 42},
        {"shard_index": 2},
    ],
)
def test_envelope_rejects_context_not_bound_to_challenge(override):
    challenge = make_challenge()
    context = make_context(challenge, **override)
    with pytest.raises(InvalidArtifactError):
        StorageChallengeEnvelope(challenge, context)


def test_context_rejects_wrong_merkle_depth_and_invalid_field_values():
    challenge = make_challenge()
    with pytest.raises(InvalidArtifactError):
        make_context(challenge, shard_path=(1,))
    with pytest.raises(InvalidArtifactError):
        make_context(challenge, shard_root=FIELD_MODULUS)
    with pytest.raises(InvalidArtifactError):
        make_context(challenge, shard_path=(1, True))
