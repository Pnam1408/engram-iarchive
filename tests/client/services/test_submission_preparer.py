from __future__ import annotations

import hashlib
from uuid import uuid4

import pytest

from engram.client.models import (
    ChunkResolutionResult,
    EncryptionKey,
    LogicalUpdatePlan,
    NewChunk,
    ResolvedChunkOccurrence,
    UpdateStrategyType,
)
from engram.client.services import (
    ClientSubmissionIntegrityError,
    ClientSubmissionPreparer,
)
from engram.commitment.encrypted_chunks import (
    EncryptedChunkCommitmentEntry,
    EncryptedChunkCommitmentService,
)
from engram.commitment.version import VersionCommitmentService
from engram.contract import StorageSubmission
from engram.metadata.logical.models import Chunk as LogicalChunk
from engram.metadata.logical.models import ChunkRef, VersionDelta
from engram.metadata.logical.services import (
    Ed25519VersionSigner,
    OrderKeyService,
    VersionBuilder,
    verify_ed25519_signature,
)
from engram.processing.artifacts import Chunk as ProcessingChunk
from engram.processing.encryption import AESGCMEncryptor
from engram.processing.payload.format import encode_record


class FakeKeyProvider:
    def __init__(self, key: EncryptionKey | None = None):
        self.key = key or EncryptionKey("key-a", b"k" * 32)
        self.calls: list[str] = []

    def get_key(self, object_id: str) -> EncryptionKey:
        self.calls.append(object_id)
        return self.key


def make_plan(*, with_new_chunk: bool = True):
    object_id = "object-a"
    signer = Ed25519VersionSigner.generate()
    version_id = str(uuid4())
    created_at = 100
    previous_refs = ()
    resulting_refs = ()
    added_refs = ()
    occurrences = ()
    new_chunks = ()

    if with_new_chunk:
        plaintext = b"submission-preparer-test"
        processing_chunk = ProcessingChunk(
            index=0,
            offset=0,
            size=len(plaintext),
            sha256=hashlib.sha256(plaintext).hexdigest(),
            data=plaintext,
        )
        chunk_id = str(uuid4())
        metadata = LogicalChunk(
            object_id=object_id,
            chunk_id=chunk_id,
            content_hash=bytes.fromhex(processing_chunk.sha256),
            plaintext_size=processing_chunk.size,
            created_at=created_at,
        )
        new_chunks = (NewChunk(metadata, processing_chunk),)
        occurrences = (
            ResolvedChunkOccurrence(
                chunk_id=chunk_id,
                source_index=0,
                source_offset=0,
                plaintext_size=processing_chunk.size,
            ),
        )
        ref = ChunkRef(
            chunk_ref_id=str(uuid4()),
            chunk_id=chunk_id,
            order_key=OrderKeyService().generate_between(None, None),
        )
        added_refs = (ref,)
        resulting_refs = (ref,)

    delta = VersionDelta(
        object_id=object_id,
        version_id=version_id,
        sequence=1,
        added_chunks=added_refs,
        removed_chunk_ref_ids=(),
        created_at=created_at,
    )
    built = VersionBuilder().build(
        object_id=object_id,
        head_sequence=0,
        head_version_id=None,
        parent_version=None,
        delta=delta,
        signer=signer,
    )
    plan = LogicalUpdatePlan(
        version=built.version,
        delta=built.delta,
        previous_chunk_refs=previous_refs,
        resulting_chunk_refs=resulting_refs,
        chunk_resolution=ChunkResolutionResult(
            occurrences=occurrences,
            new_chunks=new_chunks,
        ),
        strategy=UpdateStrategyType.SPARSE_UPDATE,
    )
    return plan, signer


def make_preparer(key_provider: FakeKeyProvider | None = None):
    provider = key_provider or FakeKeyProvider()
    return (
        ClientSubmissionPreparer(
            key_provider=provider,
            encryptor=AESGCMEncryptor(),
            encrypted_chunk_commitment_service=EncryptedChunkCommitmentService(),
            version_commitment_service=VersionCommitmentService(),
        ),
        provider,
    )


def test_prepare_builds_candidate_and_encrypted_submission_with_content_hash_root():
    plan, signer = make_plan()
    preparer, provider = make_preparer()

    prepared = preparer.prepare(plan, signer=signer)

    assert prepared.version_id == plan.version.version_id
    assert prepared.candidate.version == plan.version
    assert prepared.candidate.delta == plan.delta
    assert prepared.encrypted_submission.delta == plan.delta
    assert len(prepared.encrypted_chunks) == 1
    assert provider.calls == [plan.version.object_id]

    encrypted = prepared.encrypted_chunks[0]
    metadata = plan.new_chunks[0].chunk_metadata
    assert encrypted.chunk_id == metadata.chunk_id
    assert encrypted.plaintext_sha256 == metadata.content_hash.hex()

    entry = EncryptedChunkCommitmentEntry(
        object_id=encrypted.object_id,
        chunk_id=encrypted.chunk_id,
        content_hash=metadata.content_hash,
        record_hash=hashlib.sha256(encode_record(encrypted)).digest(),
    )
    expected_root = EncryptedChunkCommitmentService().compute_root((entry,))
    storage = prepared.candidate.storage_submission
    assert storage.encrypted_chunk_root == expected_root

    storage_hash = VersionCommitmentService().compute_storage_submission_hash(
        plan.version,
        expected_root,
    )
    assert verify_ed25519_signature(
        public_key=signer.public_key,
        payload=storage_hash,
        signature=storage.signature,
    )


def test_prepare_empty_payload_uses_canonical_empty_root_without_fetching_key():
    plan, signer = make_plan(with_new_chunk=False)
    preparer, provider = make_preparer()

    prepared = preparer.prepare(plan, signer=signer)

    expected_root = EncryptedChunkCommitmentService().compute_root(())
    assert prepared.encrypted_chunks == ()
    assert prepared.candidate.storage_submission.encrypted_chunk_root == expected_root
    assert provider.calls == []


def test_prepare_rejects_signer_that_does_not_match_version_writer():
    plan, _ = make_plan()
    preparer, provider = make_preparer()
    other_signer = Ed25519VersionSigner.generate()

    with pytest.raises(ClientSubmissionIntegrityError):
        preparer.prepare(plan, signer=other_signer)

    assert provider.calls == []


def test_prepare_rejects_invalid_version_signature_before_encryption():
    plan, signer = make_plan()
    invalid_version = type(plan.version)(
        version_id=plan.version.version_id,
        object_id=plan.version.object_id,
        sequence=plan.version.sequence,
        parent_version_id=plan.version.parent_version_id,
        delta_root=plan.version.delta_root,
        previous_version_hash=plan.version.previous_version_hash,
        codec=plan.version.codec,
        writer_public_key=plan.version.writer_public_key,
        signature=b"x" * 64,
        created_at=plan.version.created_at,
    )
    invalid_plan = LogicalUpdatePlan(
        version=invalid_version,
        delta=plan.delta,
        previous_chunk_refs=plan.previous_chunk_refs,
        resulting_chunk_refs=plan.resulting_chunk_refs,
        chunk_resolution=plan.chunk_resolution,
        strategy=plan.strategy,
    )
    preparer, provider = make_preparer()

    with pytest.raises(ClientSubmissionIntegrityError):
        preparer.prepare(invalid_plan, signer=signer)

    assert provider.calls == []


def test_prepared_contract_keeps_candidate_and_payload_storage_submission_identical():
    plan, signer = make_plan()
    preparer, _ = make_preparer()
    prepared = preparer.prepare(plan, signer=signer)

    assert (
        prepared.candidate.storage_submission
        is prepared.encrypted_submission.storage_submission
    )
