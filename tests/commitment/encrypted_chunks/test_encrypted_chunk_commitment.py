from uuid import uuid4

import pytest

from engram.commitment.encrypted_chunks import (
    EncryptedChunkCommitmentEntry,
    EncryptedChunkCommitmentService,
)


def make_entry(*, content_hash=b"c" * 32, record_hash=b"r" * 32, chunk_id=None):
    return EncryptedChunkCommitmentEntry(
        object_id="object-a",
        chunk_id=chunk_id or str(uuid4()),
        content_hash=content_hash,
        record_hash=record_hash,
    )


def test_entry_requires_bytes_content_hash():
    with pytest.raises(TypeError, match="content_hash must be bytes"):
        make_entry(content_hash="c" * 64)


def test_entry_requires_32_byte_content_hash():
    with pytest.raises(ValueError, match="content_hash must contain exactly 32 bytes"):
        make_entry(content_hash=b"short")


def test_root_commits_to_content_hash_independently_of_record_hash():
    service = EncryptedChunkCommitmentService()
    chunk_id = str(uuid4())

    first = make_entry(content_hash=b"a" * 32, chunk_id=chunk_id)
    changed_content_hash = make_entry(
        content_hash=b"b" * 32,
        chunk_id=chunk_id,
    )

    assert service.compute_root((first,)) != service.compute_root(
        (changed_content_hash,)
    )


def test_root_commits_to_record_hash_independently_of_content_hash():
    service = EncryptedChunkCommitmentService()
    chunk_id = str(uuid4())

    first = make_entry(record_hash=b"a" * 32, chunk_id=chunk_id)
    changed_record_hash = make_entry(
        record_hash=b"b" * 32,
        chunk_id=chunk_id,
    )

    assert service.compute_root((first,)) != service.compute_root(
        (changed_record_hash,)
    )


def test_root_is_independent_of_entry_order():
    service = EncryptedChunkCommitmentService()
    first = make_entry(content_hash=b"a" * 32)
    second = make_entry(content_hash=b"b" * 32)

    assert service.compute_root((first, second)) == service.compute_root(
        (second, first)
    )
