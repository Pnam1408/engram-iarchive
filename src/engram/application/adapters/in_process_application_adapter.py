"""In-process adapter implementing the Application inbound port."""

from __future__ import annotations

import time

from engram.application.context import ApplicationContext
from engram.application.models.pending_version import PendingCommitStatus
from engram.application.ports import (
    ApplicationPort,
    EncryptedChunkSubmission,
    EncryptedChunkSubmissionReceipt,
    ObjectChunkEntry,
    ObjectUpdateContext,
    ObjectPendingState,
    PendingVersionStatusEntry,
    ObjectRecoveryContext,
    PendingVersionRecoveryEntry,
    RecoverablePendingChunk,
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
from engram.metadata.pending.repositories import (
    ObjectPendingHeadRepository,
    PendingChunkSourceRepository,
)
from engram.application.staging.resolver import StagedChunkMetadataResolver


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
        self._pending_heads = ObjectPendingHeadRepository(db)
        self._pending_chunk_sources = PendingChunkSourceRepository(db)
        self._staged_chunk_metadata = StagedChunkMetadataResolver(
            self._pending_chunk_sources,
            context.submission_staging,
        )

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

    def get_object_pending_state(
        self,
        object_id: str,
    ) -> ObjectPendingState:
        if not isinstance(object_id, str) or not object_id.strip():
            raise ValueError("object_id must be a non-empty string")

        with self._context.object_lock_manager.lock_for(object_id):
            return self._build_object_pending_state(object_id, self._observed_at())

    def get_object_recovery_context(
        self,
        object_id: str,
    ) -> ObjectRecoveryContext:
        if not isinstance(object_id, str) or not object_id.strip():
            raise ValueError("object_id must be a non-empty string")

        with self._context.object_lock_manager.lock_for(object_id):
            observed_at = self._observed_at()
            committed = self._build_object_update_context(object_id)
            pending_state = self._build_object_pending_state(object_id, observed_at)
            pending_records = tuple(
                pending
                for pending in self._context.pending_version_repository.list_for_object(object_id)
                if pending.commit_status is PendingCommitStatus.PENDING
            )

            recovery_entries = tuple(
                PendingVersionRecoveryEntry(
                    version=pending.version,
                    delta=pending.delta,
                    admitted_at=pending.admitted_at,
                    ciphertext_status=pending.ciphertext_status,
                    storage_status=pending.storage_status,
                    commit_status=pending.commit_status,
                )
                for pending in pending_records
            )
            recoverable_chunks = self._build_recoverable_pending_chunks(
                object_id,
                {pending.version.version_id for pending in pending_records},
                committed.active_chunks,
            )
            return ObjectRecoveryContext(
                committed_context=committed,
                pending_state=pending_state,
                pending_versions=recovery_entries,
                recoverable_chunks=recoverable_chunks,
                observed_at=observed_at,
            )

    @staticmethod
    def _observed_at() -> int:
        return time.time_ns() // 1_000_000

    def _build_object_pending_state(
        self,
        object_id: str,
        observed_at: int,
    ) -> ObjectPendingState:
        obj = self._objects.get(object_id)
        if obj is None:
            raise ObjectNotFoundError(f"Object {object_id!r} does not exist")

        head = self._pending_heads.get(object_id)
        records = self._context.pending_version_repository.list_for_object(object_id)
        entries = tuple(
            PendingVersionStatusEntry(
                version_id=pending.version.version_id,
                sequence=pending.version.sequence,
                parent_version_id=pending.version.parent_version_id,
                admitted_at=pending.admitted_at,
                ciphertext_status=pending.ciphertext_status,
                storage_status=pending.storage_status,
                commit_status=pending.commit_status,
            )
            for pending in records
        )
        active = tuple(
            pending for pending in records
            if pending.commit_status is PendingCommitStatus.PENDING
        )

        previous_version_id = obj.head_version_id
        expected_sequence = obj.head_sequence + 1
        for pending in active:
            if pending.version.sequence != expected_sequence:
                raise ObjectUpdateContextConsistencyError(
                    "Active Pending Versions are not contiguous after the committed head"
                )
            if pending.version.parent_version_id != previous_version_id:
                raise ObjectUpdateContextConsistencyError(
                    "Active Pending Version parent does not match the preceding logical head"
                )
            previous_version_id = pending.version.version_id
            expected_sequence += 1

        if head is None:
            if active:
                raise ObjectUpdateContextConsistencyError(
                    "Active Pending Versions exist without ObjectPendingHead"
                )
            pending_head_version_id = None
            pending_head_sequence = 0
        else:
            if not active:
                raise ObjectUpdateContextConsistencyError(
                    "ObjectPendingHead exists without an active Pending Version"
                )
            tail = active[-1]
            if (
                tail.version.version_id != head.pending_version_id
                or tail.version.sequence != head.sequence
            ):
                raise ObjectUpdateContextConsistencyError(
                    "ObjectPendingHead does not reference the highest active Pending Version"
                )
            pending_head_version_id = head.pending_version_id
            pending_head_sequence = head.sequence

        return ObjectPendingState(
            object_id=object_id,
            committed_head_version_id=obj.head_version_id,
            committed_head_sequence=obj.head_sequence,
            pending_head_version_id=pending_head_version_id,
            pending_head_sequence=pending_head_sequence,
            pending_versions=entries,
            observed_at=observed_at,
        )

    def _build_recoverable_pending_chunks(
        self,
        object_id: str,
        active_version_ids: set[str],
        committed_chunks: tuple[ObjectChunkEntry, ...],
    ) -> tuple[RecoverablePendingChunk, ...]:
        if not active_version_ids:
            return ()

        source_repository = self._pending_chunk_sources
        source_by_chunk: dict[str, list] = {}
        for pending in self._context.pending_version_repository.list_for_object(object_id):
            if pending.version.version_id not in active_version_ids:
                continue
            for source in source_repository.list_by_source(
                object_id,
                pending.version.version_id,
            ):
                source_by_chunk.setdefault(source.chunk_id, []).append(source)

        result: list[RecoverablePendingChunk] = []
        committed_chunk_ids = {entry.chunk.chunk_id for entry in committed_chunks}
        dedup_keys: dict[tuple[bytes, int], str] = {
            (entry.chunk.content_hash, entry.chunk.plaintext_size): entry.chunk.chunk_id
            for entry in committed_chunks
        }
        for chunk_id in sorted(source_by_chunk):
            # A committed Chunk is already recoverable from ObjectUpdateContext;
            # do not downgrade its Client-side status to PENDING.
            if chunk_id in committed_chunk_ids:
                continue

            # The resolver verifies every registered source for this Object-scoped
            # ChunkID, including byte-for-byte consistency across duplicate sources.
            resolved = self._staged_chunk_metadata.resolve_from_sources(
                object_id,
                chunk_id,
                tuple(source_by_chunk[chunk_id]),
            )
            record = resolved.record
            if record.object_id != object_id or record.chunk_id != chunk_id:
                raise ObjectUpdateContextConsistencyError(
                    "Resolved staged record identity does not match its source"
                )
            active_sources = source_by_chunk[chunk_id]
            # Pending records are returned in sequence order, so the first
            # registered active source is the earliest origin in the chain.
            origin_version_id = active_sources[0].source_version_id
            key = (resolved.content_hash, record.plaintext_size)
            previous_chunk_id = dedup_keys.get(key)
            if previous_chunk_id is not None and previous_chunk_id != chunk_id:
                raise ObjectUpdateContextConsistencyError(
                    "Different active pending ChunkIDs share the same Object-scoped dedup key"
                )
            dedup_keys[key] = chunk_id
            result.append(
                RecoverablePendingChunk(
                    object_id=object_id,
                    chunk_id=chunk_id,
                    content_hash=resolved.content_hash,
                    plaintext_size=record.plaintext_size,
                    origin_version_id=origin_version_id,
                )
            )

        return tuple(result)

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

        result = self._context.orchestrator.admit_version(candidate)
        pending = result.pending_version

        return VersionAdmissionReceipt(
            object_id=pending.version.object_id,
            version_id=pending.version.version_id,
            sequence=pending.version.sequence,
            admitted_at=pending.admitted_at,
            status=result.status,
        )

    def submit_encrypted_chunks(
        self,
        submission: EncryptedChunkSubmission,
    ) -> EncryptedChunkSubmissionReceipt:
        if not isinstance(submission, EncryptedChunkSubmission):
            raise TypeError("submission must be an EncryptedChunkSubmission")

        result = self._context.orchestrator.submit_encrypted_chunks(submission)

        ingestion = result.ingestion

        return EncryptedChunkSubmissionReceipt(
            version_id=ingestion.version_id,
            submitted_chunk_ids=ingestion.submitted_chunk_ids,
            accepted_chunk_count=ingestion.accepted_chunk_count,
            ciphertext_verified=ingestion.ciphertext_verified,
            availability_satisfied=ingestion.availability_satisfied,
            forwarded_to_generation=ingestion.forwarded_to_generation,
        )
