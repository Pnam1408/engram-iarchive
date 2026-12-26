"""Prepare a logical update as a signed, encrypted Application submission."""

from __future__ import annotations

import hashlib
from engram.client.contracts.key_provider import KeyProvider
from engram.client.models import EncryptionKey, LogicalUpdatePlan
from engram.client.models.prepared_client_submission import PreparedClientSubmission
from engram.commitment.encrypted_chunks import (
    EncryptedChunkCommitmentEntry,
    EncryptedChunkCommitmentService,
)
from engram.commitment.version import VersionCommitmentService
from engram.metadata.logical.services import VersionSigner, verify_ed25519_signature
from engram.processing.artifacts import EncryptedChunk
from engram.processing.contracts.encryption import Encryptor
from engram.processing.exceptions import PayloadError
from engram.processing.payload.format import encode_record
from engram.contract import StorageSubmission


class ClientSubmissionPreparationError(RuntimeError):
    """Base error raised while preparing a Client submission."""


class ClientSubmissionIntegrityError(ClientSubmissionPreparationError):
    """The logical plan or generated encrypted artifacts violate invariants."""


class ClientSubmissionEncryptionError(ClientSubmissionPreparationError):
    """A NewChunk could not be encrypted."""


class ClientSubmissionPreparer:
    """Encrypt NewChunks and bind them to the already-signed logical Version.

    This service does not perform Application calls, repository writes, or retry
    management. Its output is immutable and can be persisted by a later workflow
    coordinator before admission is attempted.
    """

    def __init__(
        self,
        key_provider: KeyProvider,
        encryptor: Encryptor,
        encrypted_chunk_commitment_service: EncryptedChunkCommitmentService,
        version_commitment_service: VersionCommitmentService,
    ) -> None:
        dependencies = (
            ("key_provider", key_provider, "get_key"),
            ("encryptor", encryptor, "encrypt"),
            (
                "encrypted_chunk_commitment_service",
                encrypted_chunk_commitment_service,
                "compute_root",
            ),
            (
                "version_commitment_service",
                version_commitment_service,
                "compute_storage_submission_hash",
            ),
        )
        for name, dependency, method_name in dependencies:
            if dependency is None:
                raise TypeError(f"{name} is required")
            if not callable(getattr(dependency, method_name, None)):
                raise TypeError(f"{name} must provide {method_name}()")

        self._key_provider = key_provider
        self._encryptor = encryptor
        self._chunk_commitments = encrypted_chunk_commitment_service
        self._version_commitments = version_commitment_service

    def prepare(
        self,
        plan: LogicalUpdatePlan,
        *,
        signer: VersionSigner,
    ) -> PreparedClientSubmission:
        if not isinstance(plan, LogicalUpdatePlan):
            raise TypeError("plan must be a LogicalUpdatePlan")
        if (
            not callable(getattr(signer, "sign", None))
            or not isinstance(getattr(signer, "public_key", None), bytes)
        ):
            raise TypeError("signer must provide public_key and sign(payload)")

        version = plan.version
        if signer.public_key != version.writer_public_key:
            raise ClientSubmissionIntegrityError(
                "Storage Submission signer must match Version writer_public_key"
            )

        manifest_hash = self._version_commitments.compute_manifest_hash(version)
        if not verify_ed25519_signature(
            public_key=version.writer_public_key,
            payload=manifest_hash,
            signature=version.signature,
        ):
            raise ClientSubmissionIntegrityError(
                "LogicalUpdatePlan contains an invalid Version signature"
            )

        encrypted_chunks: list[EncryptedChunk] = []
        commitment_entries: list[EncryptedChunkCommitmentEntry] = []

        if plan.new_chunks:
            try:
                encryption_key = self._key_provider.get_key(version.object_id)
            except Exception as exc:
                raise ClientSubmissionEncryptionError(
                    "Failed to obtain the Object encryption key"
                ) from exc
            if not isinstance(encryption_key, EncryptionKey):
                raise ClientSubmissionIntegrityError(
                    "KeyProvider must return an EncryptionKey"
                )

            for new_chunk in plan.new_chunks:
                metadata = new_chunk.chunk_metadata
                try:
                    encrypted = self._encryptor.encrypt(
                        new_chunk.plaintext_chunk,
                        object_id=metadata.object_id,
                        chunk_id=metadata.chunk_id,
                        key=encryption_key.key,
                        key_id=encryption_key.key_id,
                    )
                except Exception as exc:
                    raise ClientSubmissionEncryptionError(
                        f"Failed to encrypt ChunkID {metadata.chunk_id}"
                    ) from exc

                self._validate_encrypted_chunk(
                    encrypted,
                    object_id=metadata.object_id,
                    chunk_id=metadata.chunk_id,
                    plaintext_size=metadata.plaintext_size,
                    content_hash=metadata.content_hash,
                    key_id=encryption_key.key_id,
                )

                try:
                    record_hash = hashlib.sha256(encode_record(encrypted)).digest()
                    commitment_entries.append(
                        EncryptedChunkCommitmentEntry(
                            object_id=metadata.object_id,
                            chunk_id=metadata.chunk_id,
                            content_hash=metadata.content_hash,
                            record_hash=record_hash,
                        )
                    )
                except (PayloadError, TypeError, ValueError, OverflowError) as exc:
                    raise ClientSubmissionIntegrityError(
                        f"Failed to commit encrypted ChunkID {metadata.chunk_id}"
                    ) from exc

                encrypted_chunks.append(encrypted)

        try:
            encrypted_chunk_root = self._chunk_commitments.compute_root(
                tuple(commitment_entries)
            )
            storage_submission_hash = (
                self._version_commitments.compute_storage_submission_hash(
                    version,
                    encrypted_chunk_root,
                )
            )
            storage_signature = signer.sign(storage_submission_hash)
        except Exception as exc:
            raise ClientSubmissionPreparationError(
                "Failed to create the StorageSubmission commitment or signature"
            ) from exc

        if not isinstance(storage_signature, bytes) or len(storage_signature) != 64:
            raise ClientSubmissionIntegrityError(
                "Storage Submission signer must return a 64-byte Ed25519 signature"
            )

        from engram.application.ports.models import (
            EncryptedChunkSubmission,
            VersionCandidate,
        )

        storage_submission = StorageSubmission(
            version_id=version.version_id,
            encrypted_chunk_root=encrypted_chunk_root,
            signature=storage_signature,
        )
        candidate = VersionCandidate(
            version=version,
            delta=plan.delta,
            storage_submission=storage_submission,
        )
        encrypted_submission = EncryptedChunkSubmission(
            delta=plan.delta,
            storage_submission=storage_submission,
            chunks=tuple(encrypted_chunks),
        )

        # Defensive postcondition: every NewChunk is transported exactly once,
        # and no reused physical Chunk is accidentally uploaded.
        expected_ids = tuple(
            item.chunk_metadata.chunk_id for item in plan.new_chunks
        )
        actual_ids = tuple(item.chunk_id for item in encrypted_chunks)
        if len(actual_ids) != len(set(actual_ids)) or set(actual_ids) != set(expected_ids):
            raise ClientSubmissionIntegrityError(
                "Encrypted payload does not exactly match LogicalUpdatePlan.new_chunks"
            )

        return PreparedClientSubmission(
            candidate=candidate,
            encrypted_submission=encrypted_submission,
        )

    @staticmethod
    def _validate_encrypted_chunk(
        encrypted: EncryptedChunk,
        *,
        object_id: str,
        chunk_id: str,
        plaintext_size: int,
        content_hash: bytes,
        key_id: str,
    ) -> None:
        if not isinstance(encrypted, EncryptedChunk):
            raise ClientSubmissionIntegrityError(
                "Encryptor must return an EncryptedChunk"
            )
        if encrypted.object_id != object_id:
            raise ClientSubmissionIntegrityError(
                "EncryptedChunk object_id does not match NewChunk"
            )
        if encrypted.chunk_id != chunk_id:
            raise ClientSubmissionIntegrityError(
                "EncryptedChunk chunk_id does not match NewChunk"
            )
        if encrypted.key_id != key_id:
            raise ClientSubmissionIntegrityError(
                "EncryptedChunk key_id does not match the selected EncryptionKey"
            )
        if encrypted.plaintext_size != plaintext_size:
            raise ClientSubmissionIntegrityError(
                "EncryptedChunk plaintext_size does not match logical metadata"
            )
        try:
            encrypted_content_hash = bytes.fromhex(encrypted.plaintext_sha256)
        except ValueError as exc:
            raise ClientSubmissionIntegrityError(
                "EncryptedChunk plaintext_sha256 is invalid"
            ) from exc
        if encrypted_content_hash != content_hash:
            raise ClientSubmissionIntegrityError(
                "EncryptedChunk plaintext_sha256 does not match logical content_hash"
            )
