"""In-process adapter implementing the Application inbound port."""

from __future__ import annotations

from engram.application.context import ApplicationContext
from engram.application.ports import (
    ApplicationPort,
    EncryptedChunkSubmission,
    EncryptedChunkSubmissionReceipt,
    ObjectChunkEntry,
    ObjectUpdateContext,
    VersionAdmissionReceipt,
    VersionCandidate,
)
from engram.metadata.logical.repositories import (
    ChunkDedupIndexRepository,
    ChunkRepository,
    ObjectChunkIndexRepository,
    ObjectRepository,
    VersionRepository,
)


class ApplicationAdapterError(Exception):
    """Base error raised by the in-process Application adapter."""


class ObjectNotFoundError(ApplicationAdapterError):
    """The requested Object does not exist."""


class ObjectUpdateContextConsistencyError(ApplicationAdapterError):
    """Committed Object metadata is internally inconsistent."""


class InProcessApplicationAdapter(ApplicationPort):
    """Expose Application use cases through the ApplicationPort contract.

    This adapter is intended for an in-process Client or Mock Client.
    It does not expose MetadataDB or repositories to the Client.
    """

    def __init__(self, context: ApplicationContext) -> None:
        if not isinstance(context, ApplicationContext):
            raise TypeError("context must be an ApplicationContext")

        if context.is_closed:
            raise RuntimeError("ApplicationContext is closed")

        self._context = context

        # These repositories share the MetadataDB owned by ApplicationContext.
        db = context.db
        self._objects = ObjectRepository(db)
        self._versions = VersionRepository(db)
        self._chunks = ChunkRepository(db)
        self._object_chunk_index = ObjectChunkIndexRepository(db)
        self._dedup_index = ChunkDedupIndexRepository(db)

    def get_object_update_context(
        self,
        object_id: str,
    ) -> ObjectUpdateContext:
        if not isinstance(object_id, str) or not object_id.strip():
            raise ValueError("object_id must be a non-empty string")

        with self._context.object_lock_manager.lock_for(object_id):
            return self._build_object_update_context(object_id)

    def _build_object_update_context(
        self,
        object_id: str,
    ) -> ObjectUpdateContext:
        obj = self._objects.get(object_id)

        if obj is None:
            raise ObjectNotFoundError(f"Object {object_id!r} does not exist")

        index_sequence = self._object_chunk_index.get_sequence(object_id)

        if index_sequence != obj.head_sequence:
            raise ObjectUpdateContextConsistencyError(
                f"Object Head sequence is {obj.head_sequence}, "
                f"but Chunk Index sequence is {index_sequence}"
            )

        if obj.head_sequence == 0:
            head_version = None
        else:
            head_version = self._versions.get(
                object_id,
                obj.head_sequence,
            )

            if head_version is None or head_version.version_id != obj.head_version_id:
                raise ObjectUpdateContextConsistencyError(
                    "Object Head does not reference a valid committed Version"
                )

        refs = self._object_chunk_index.list_for_object(object_id)
        entries = []

        for ref in refs:
            chunk = self._chunks.get(object_id, ref.chunk_id)

            if chunk is None:
                raise ObjectUpdateContextConsistencyError(
                    f"Chunk metadata is missing for ChunkID {ref.chunk_id!r}"
                )

            entries.append(
                ObjectChunkEntry(
                    chunk_ref=ref,
                    chunk=chunk,
                )
            )

        return ObjectUpdateContext(
            object=obj,
            head_version=head_version,
            active_chunks=tuple(entries),
        )

    def lookup_chunk_dedup(
        self,
        object_id: str,
        content_hash: bytes,
        plaintext_size: int,
    ) -> str | None:
        if not isinstance(object_id, str) or not object_id.strip():
            raise ValueError("object_id must be a non-empty string")

        return self._dedup_index.get(
            object_id,
            content_hash,
            plaintext_size,
        )

    def admit_version(
        self,
        candidate: VersionCandidate,
    ) -> VersionAdmissionReceipt:
        if not isinstance(candidate, VersionCandidate):
            raise TypeError("candidate must be a VersionCandidate")

        pending = self._context.version_admission.admit(
            candidate.version,
            candidate.delta,
            candidate.storage_submission,
        )

        return VersionAdmissionReceipt(
            object_id=pending.version.object_id,
            version_id=pending.version.version_id,
            sequence=pending.version.sequence,
            admitted_at=pending.admitted_at,
        )

    def submit_encrypted_chunks(
        self,
        submission: EncryptedChunkSubmission,
    ) -> EncryptedChunkSubmissionReceipt:
        if not isinstance(submission, EncryptedChunkSubmission):
            raise TypeError("submission must be an EncryptedChunkSubmission")

        result = self._context.encrypted_chunk_ingestion.ingest(
            delta=submission.delta,
            chunks=submission.chunks,
            submission=submission.storage_submission,
        )

        return EncryptedChunkSubmissionReceipt(
            version_id=result.version_id,
            submitted_chunk_ids=result.submitted_chunk_ids,
            accepted_chunk_count=result.accepted_chunk_count,
            ciphertext_verified=result.ciphertext_verified,
            availability_satisfied=result.availability_satisfied,
            forwarded_to_generation=result.forwarded_to_generation,
        )
