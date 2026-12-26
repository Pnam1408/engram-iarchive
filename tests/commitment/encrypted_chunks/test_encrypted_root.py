from dataclasses import replace
from uuid import uuid4

import pytest

from engram.commitment.encrypted_chunks import (
    EncryptedChunkCommitmentEntry,
    EncryptedChunkCommitmentService,
)


def make_entry(
    *,
    chunk_id: str | None = None,
    content_hash: bytes = b"c" * 32,
    record_hash: bytes = b"a" * 32,
) -> EncryptedChunkCommitmentEntry:
    return EncryptedChunkCommitmentEntry(
        object_id="object-A",
        chunk_id=chunk_id or str(uuid4()),
        content_hash=content_hash,
        record_hash=record_hash,
    )


@pytest.fixture
def service():
    return EncryptedChunkCommitmentService()


def test_root_is_deterministic(service):
    entries = (
        make_entry(),
        make_entry(),
        make_entry(),
    )

    assert service.compute_root(entries) == service.compute_root(entries)


def test_root_is_independent_of_input_order(service):
    first = make_entry()
    second = make_entry()
    third = make_entry()

    root_a = service.compute_root((first, second, third))
    root_b = service.compute_root((third, first, second))

    assert root_a == root_b


def test_root_changes_when_record_hash_changes(service):
    entry = make_entry()
    modified = replace(entry, record_hash=b"b" * 32)

    assert service.compute_root((entry,)) != service.compute_root((modified,))


def test_root_changes_when_chunk_identity_changes(service):
    entry = make_entry()
    modified = replace(entry, chunk_id=str(uuid4()))

    assert service.compute_root((entry,)) != service.compute_root((modified,))


def test_empty_set_has_deterministic_root(service):
    root = service.compute_root(())

    assert type(root) is bytes
    assert len(root) == 32
    assert root == service.compute_root(())


def test_verify_root_accepts_matching_root(service):
    entries = (
        make_entry(),
        make_entry(),
    )
    root = service.compute_root(entries)

    assert service.verify_root(entries, root)


def test_verify_root_rejects_mismatch(service):
    entries = (make_entry(),)

    assert not service.verify_root(entries, b"x" * 32)


def test_rejects_entries_from_multiple_objects(service):
    first = make_entry()
    second = replace(make_entry(), object_id="object-B")

    with pytest.raises(ValueError, match="same Object"):
        service.compute_root((first, second))


def test_rejects_duplicate_chunk_id(service):
    chunk_id = str(uuid4())
    first = make_entry(chunk_id=chunk_id)
    second = make_entry(chunk_id=chunk_id)

    with pytest.raises(ValueError, match="duplicate chunk_id"):
        service.compute_root((first, second))
