from __future__ import annotations

import hashlib

import pytest

from engram.processing.exceptions import StorageConflictError, StorageIOError
from engram.processing.storage.backends.filesystem import FilesystemStorageBackend
from engram.processing.storage.config import FilesystemStorageConfig
from engram.processing.storage.nodes import (
    NodeIdentity,
    ReadShardRequest,
    StoreShardRequest,
)
from engram.processing.storage.nodes.exceptions import (
    StorageNodeIntegrityError,
    StorageNodeShardNotFoundError,
    StorageNodeUnavailableError,
)
from engram.processing.storage.nodes.mock_node import MockStorageNode
from engram.processing.storage.nodes.signing import (
    Ed25519NodeSigner,
    StorageAckSigningFields,
    canonical_storage_ack_payload,
    verify_node_signature,
)


def make_request(data: bytes = b"encoded shard payload", **overrides) -> StoreShardRequest:
    values = {
        "placement_id": "placement-1",
        "generation_id": "generation-1",
        "shard_index": 2,
        "shard_hash": hashlib.sha256(data).hexdigest(),
        "shard_size": len(data),
        "storage_locator": "generations/generation-1/shards/2",
        "shard_data": data,
    }
    values.update(overrides)
    return StoreShardRequest(**values)


def make_node(tmp_path, *, signer=None, clock_ms=None) -> tuple[MockStorageNode, Ed25519NodeSigner]:
    actual_signer = signer or Ed25519NodeSigner.generate()
    backend = FilesystemStorageBackend(
        FilesystemStorageConfig(root_dir=tmp_path / "node-storage")
    )
    node = MockStorageNode(
        NodeIdentity("miner-1"),
        backend,
        actual_signer,
        clock_ms=clock_ms or (lambda: 1_800_000_000_123),
    )
    return node, actual_signer


def test_store_shard_persists_reads_back_and_returns_valid_signed_ack(tmp_path) -> None:
    node, signer = make_node(tmp_path)
    request = make_request()

    result = node.store_shard(request)

    assert result.node_id == "miner-1"
    assert result.placement_id == request.placement_id
    assert result.generation_id == request.generation_id
    assert result.shard_index == request.shard_index
    assert result.storage_locator == request.storage_locator
    assert result.shard_hash == request.shard_hash
    assert result.stored_size == request.shard_size
    assert result.issued_at == 1_800_000_000_123

    fields = StorageAckSigningFields(
        node_id=result.node_id,
        placement_id=result.placement_id,
        generation_id=result.generation_id,
        shard_index=result.shard_index,
        storage_locator=result.storage_locator,
        shard_hash=result.shard_hash,
        stored_size=result.stored_size,
        issued_at=result.issued_at,
    )
    assert verify_node_signature(
        signer.public_key,
        canonical_storage_ack_payload(fields),
        result.signature,
    )

    assert node._backend.get(request.storage_locator) == request.shard_data


def test_store_shard_is_idempotent_for_same_content(tmp_path) -> None:
    node, signer = make_node(tmp_path)
    request = make_request()

    first = node.store_shard(request)
    second = node.store_shard(request)

    assert first.shard_hash == second.shard_hash
    assert first.stored_size == second.stored_size
    assert first.signature != b""
    assert second.signature != b""
    assert verify_node_signature(
        signer.public_key,
        canonical_storage_ack_payload(
            StorageAckSigningFields(
                node_id=second.node_id,
                placement_id=second.placement_id,
                generation_id=second.generation_id,
                shard_index=second.shard_index,
                storage_locator=second.storage_locator,
                shard_hash=second.shard_hash,
                stored_size=second.stored_size,
                issued_at=second.issued_at,
            )
        ),
        second.signature,
    )


def test_store_shard_rejects_noncanonical_locator(tmp_path) -> None:
    node, _ = make_node(tmp_path)
    request = make_request(storage_locator="some/other/location")

    with pytest.raises(StorageNodeIntegrityError, match="canonical shard locator"):
        node.store_shard(request)


def test_store_shard_rejects_hash_mismatch_before_persisting(tmp_path) -> None:
    node, _ = make_node(tmp_path)
    request = make_request(shard_hash="0" * 64)

    with pytest.raises(StorageNodeIntegrityError, match="SHA-256"):
        node.store_shard(request)

    assert not node._backend.exists("generations/generation-1/shards/2")


class ConflictingBackend:
    def __init__(self) -> None:
        self.data = b"different content"

    def put(self, key: str, data: bytes):
        raise StorageConflictError("conflict")

    def get(self, key: str) -> bytes:
        return self.data

    def exists(self, key: str) -> bool:
        return True

    def stat(self, key: str):
        raise NotImplementedError

    def delete(self, key: str) -> None:
        raise NotImplementedError


def test_store_shard_maps_backend_conflict_to_integrity_error() -> None:
    node = MockStorageNode(
        NodeIdentity("miner-1"),
        ConflictingBackend(),
        Ed25519NodeSigner.generate(),
    )

    with pytest.raises(StorageNodeIntegrityError, match="different shard data"):
        node.store_shard(make_request())


class BrokenSigner:
    @property
    def public_key(self) -> bytes:
        return b""

    def sign(self, payload: bytes) -> bytes:
        raise RuntimeError("signing unavailable")


def test_store_shard_can_be_retried_after_signing_failure(tmp_path) -> None:
    node, _ = make_node(tmp_path, signer=BrokenSigner())
    request = make_request()

    with pytest.raises(StorageNodeUnavailableError, match="could not sign"):
        node.store_shard(request)

    # The persisted object remains safe; a later retry with a working signer
    # can acknowledge the same immutable content.
    assert node._backend.get(request.storage_locator) == request.shard_data


def make_read_request(**overrides) -> ReadShardRequest:
    values = {
        "generation_id": "generation-1",
        "shard_index": 2,
        "storage_locator": "generations/generation-1/shards/2",
    }
    values.update(overrides)
    return ReadShardRequest(**values)


def test_read_shard_returns_persisted_bytes_and_node_identity(tmp_path) -> None:
    node, _ = make_node(tmp_path)
    store_request = make_request()
    node.store_shard(store_request)

    result = node.read_shard(make_read_request())

    assert result.node_id == "miner-1"
    assert result.generation_id == store_request.generation_id
    assert result.shard_index == store_request.shard_index
    assert result.shard_data == store_request.shard_data


def test_read_shard_reports_missing_shard(tmp_path) -> None:
    node, _ = make_node(tmp_path)

    with pytest.raises(StorageNodeShardNotFoundError):
        node.read_shard(make_read_request())


def test_read_shard_rejects_noncanonical_locator(tmp_path) -> None:
    node, _ = make_node(tmp_path)

    with pytest.raises(StorageNodeIntegrityError, match="canonical shard locator"):
        node.read_shard(make_read_request(storage_locator="other/key"))


def test_read_shard_maps_backend_io_error_to_unavailable(tmp_path, monkeypatch) -> None:
    node, _ = make_node(tmp_path)
    request = make_request()
    node.store_shard(request)

    def fail_get(_key: str) -> bytes:
        raise StorageIOError("disk unavailable")

    monkeypatch.setattr(node._backend, "get", fail_get)
    with pytest.raises(StorageNodeUnavailableError, match="could not read"):
        node.read_shard(make_read_request())


def test_read_shard_detects_backend_metadata_mismatch(tmp_path, monkeypatch) -> None:
    node, _ = make_node(tmp_path)
    node.store_shard(make_request())
    original_stat = node._backend.stat

    def mismatched_stat(key: str):
        metadata = original_stat(key)
        from engram.processing.storage.models import StorageObject

        return StorageObject(
            key=metadata.key,
            size=metadata.size + 1,
            sha256=metadata.sha256,
        )

    monkeypatch.setattr(node._backend, "stat", mismatched_stat)
    with pytest.raises(StorageNodeIntegrityError, match="backend storage metadata"):
        node.read_shard(make_read_request())


def test_has_shard_reports_local_existence(tmp_path) -> None:
    node, _ = make_node(tmp_path)
    request = make_request()

    assert not node.has_shard(
        request.generation_id, request.shard_index, request.storage_locator
    )

    node.store_shard(request)

    assert node.has_shard(
        request.generation_id, request.shard_index, request.storage_locator
    )


def test_has_shard_rejects_noncanonical_locator(tmp_path) -> None:
    node, _ = make_node(tmp_path)

    with pytest.raises(StorageNodeIntegrityError, match="canonical shard locator"):
        node.has_shard("generation-1", 2, "other/key")


def test_has_shard_maps_backend_io_error_to_unavailable(tmp_path, monkeypatch) -> None:
    node, _ = make_node(tmp_path)

    def fail_exists(_key: str) -> bool:
        raise StorageIOError("disk unavailable")

    monkeypatch.setattr(node._backend, "exists", fail_exists)
    with pytest.raises(StorageNodeUnavailableError, match="check local shard"):
        node.has_shard("generation-1", 2, "generations/generation-1/shards/2")
