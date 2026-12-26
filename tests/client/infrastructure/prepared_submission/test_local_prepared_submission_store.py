import hashlib
import json

import pytest

from engram.client.infrastructure.prepared_submission import (
    LocalPreparedSubmissionStore,
    PreparedSubmissionStoreConflict,
    PreparedSubmissionStoreIntegrityError,
)
from engram.processing.artifacts import EncryptedChunk


def chunk(chunk_id="chunk-1", ciphertext=b"ciphertext"):
    return EncryptedChunk(
        object_id="object-1",
        chunk_id=chunk_id,
        algorithm="AES-256-GCM",
        key_id="key-1",
        nonce=b"0123456789ab",
        ciphertext=ciphertext,
        plaintext_size=5,
        plaintext_sha256=hashlib.sha256(b"hello").hexdigest(),
        aad_version=2,
    )


def test_save_and_load_round_trip(tmp_path):
    store = LocalPreparedSubmissionStore(tmp_path / "prepared")
    original = (chunk(),)
    root = b"r" * 32

    manifest = store.save("object-1", "version-1", original, root)
    restored = store.load("object-1", "version-1")

    assert restored == original
    assert manifest["chunk_count"] == 1
    assert store.exists("object-1", "version-1")


def test_empty_payload_is_supported(tmp_path):
    store = LocalPreparedSubmissionStore(tmp_path / "prepared")
    manifest = store.save("object-1", "version-empty", (), b"e" * 32)

    assert manifest["chunk_count"] == 0
    assert store.load("object-1", "version-empty") == ()


def test_identical_save_is_idempotent(tmp_path):
    store = LocalPreparedSubmissionStore(tmp_path / "prepared")
    payload = (chunk(),)

    first = store.save("object-1", "version-1", payload, b"r" * 32)
    second = store.save("object-1", "version-1", payload, b"r" * 32)

    assert first == second


def test_different_payload_for_same_version_conflicts(tmp_path):
    store = LocalPreparedSubmissionStore(tmp_path / "prepared")
    store.save("object-1", "version-1", (chunk(),), b"r" * 32)

    with pytest.raises(PreparedSubmissionStoreConflict):
        store.save("object-1", "version-1", (chunk(ciphertext=b"other"),), b"r" * 32)


def test_corrupted_ciphertext_is_rejected(tmp_path):
    store = LocalPreparedSubmissionStore(tmp_path / "prepared")
    store.save("object-1", "version-1", (chunk(),), b"r" * 32)
    manifest = store.read_manifest("object-1", "version-1")
    record_path = (
        tmp_path / "prepared"
        / store._identifier("object-1", "object_id")
        / store._identifier("version-1", "version_id")
        / manifest["chunks"][0]["ciphertext_file"]
    )
    record_path.write_bytes(b"tampered")

    with pytest.raises(PreparedSubmissionStoreIntegrityError):
        store.load("object-1", "version-1")


def test_manifest_identity_is_checked(tmp_path):
    store = LocalPreparedSubmissionStore(tmp_path / "prepared")
    store.save("object-1", "version-1", (), b"r" * 32)

    with pytest.raises(PreparedSubmissionStoreIntegrityError):
        store.load("another-object", "version-1")
