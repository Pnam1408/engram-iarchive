"""Data contracts exchanged through the Application inbound port."""

from __future__ import annotations

from dataclasses import dataclass

from engram.contract.storage_submission import StorageSubmission
from ..services.pending_version_admission import VersionAdmissionStatus
from engram.metadata.logical.models import (
    Chunk,
    ChunkRef,
    Object,
    Version,
    VersionDelta,
)
from engram.processing.artifacts import EncryptedChunk


@dataclass(frozen=True, slots=True)
class ObjectChunkEntry:
    """A logical ChunkRef and its immutable Chunk metadata."""

    chunk_ref: ChunkRef
    chunk: Chunk

    def __post_init__(self) -> None:
        if not isinstance(self.chunk_ref, ChunkRef):
            raise TypeError("chunk_ref must be a ChunkRef")

        if not isinstance(self.chunk, Chunk):
            raise TypeError("chunk must be a Chunk")

        if self.chunk_ref.chunk_id != self.chunk.chunk_id:
            raise ValueError("ChunkRef and Chunk must reference the same Chunk")

        if not self.chunk.object_id:
            raise ValueError("chunk object_id must not be empty")


@dataclass(frozen=True, slots=True)
class ObjectUpdateContext:
    """Committed logical snapshot used to construct a new Version."""

    object: Object
    head_version: Version | None
    active_chunks: tuple[ObjectChunkEntry, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.object, Object):
            raise TypeError("object must be an Object")

        if self.head_version is not None:
            if not isinstance(self.head_version, Version):
                raise TypeError("head_version must be a Version or None")

            if self.head_version.object_id != self.object.object_id:
                raise ValueError("head_version belongs to another Object")

            if (
                self.head_version.sequence != self.object.head_sequence
                or self.head_version.version_id != self.object.head_version_id
            ):
                raise ValueError("head_version does not match the Object Head")
        elif self.object.head_sequence != 0:
            raise ValueError("head_version is required for a non-empty Object Head")

        if not isinstance(self.active_chunks, tuple):
            raise TypeError("active_chunks must be a tuple")

        for entry in self.active_chunks:
            if not isinstance(entry, ObjectChunkEntry):
                raise TypeError("active_chunks must contain ObjectChunkEntry instances")

            if entry.chunk.object_id != self.object.object_id:
                raise ValueError("active chunk belongs to another Object")

        ref_ids = [entry.chunk_ref.chunk_ref_id for entry in self.active_chunks]
        order_keys = [entry.chunk_ref.order_key for entry in self.active_chunks]

        if len(ref_ids) != len(set(ref_ids)):
            raise ValueError("active_chunks contains duplicate ChunkRefID")

        if len(order_keys) != len(set(order_keys)):
            raise ValueError("active_chunks contains duplicate OrderKey")

        if any(left >= right for left, right in zip(order_keys, order_keys[1:])):
            raise ValueError("active_chunks must be ordered by OrderKey")

    @property
    def object_id(self) -> str:
        return self.object.object_id

    @property
    def head_sequence(self) -> int:
        return self.object.head_sequence

    @property
    def head_version_id(self) -> str | None:
        return self.object.head_version_id


@dataclass(frozen=True, slots=True)
class VersionCandidate:
    """A signed logical Version candidate submitted by a Client."""

    version: Version
    delta: VersionDelta
    storage_submission: StorageSubmission

    def __post_init__(self) -> None:
        if not isinstance(self.version, Version):
            raise TypeError("version must be a Version")

        if not isinstance(self.delta, VersionDelta):
            raise TypeError("delta must be a VersionDelta")

        if not isinstance(self.storage_submission, StorageSubmission):
            raise TypeError("storage_submission must be a StorageSubmission")

        version_identity = (
            self.version.object_id,
            self.version.version_id,
            self.version.sequence,
        )
        delta_identity = (
            self.delta.object_id,
            self.delta.version_id,
            self.delta.sequence,
        )

        if version_identity != delta_identity:
            raise ValueError("Version and Delta identity/sequence must match")

        if self.storage_submission.version_id != self.version.version_id:
            raise ValueError("StorageSubmission version_id must match Version")


@dataclass(frozen=True, slots=True)
class EncryptedChunkSubmission:
    """Encrypted chunks submitted for an admitted Version."""

    delta: VersionDelta
    storage_submission: StorageSubmission
    chunks: tuple[EncryptedChunk, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.delta, VersionDelta):
            raise TypeError("delta must be a VersionDelta")

        if not isinstance(self.storage_submission, StorageSubmission):
            raise TypeError("storage_submission must be a StorageSubmission")

        if not isinstance(self.chunks, tuple):
            raise TypeError("chunks must be a tuple")

        if any(not isinstance(chunk, EncryptedChunk) for chunk in self.chunks):
            raise TypeError("chunks must contain only EncryptedChunk instances")

        if self.storage_submission.version_id != self.delta.version_id:
            raise ValueError("StorageSubmission version_id must match Delta")

        chunk_ids = [chunk.chunk_id for chunk in self.chunks]

        if len(chunk_ids) != len(set(chunk_ids)):
            raise ValueError("chunks contains duplicate chunk_id")

        if any(chunk.object_id != self.delta.object_id for chunk in self.chunks):
            raise ValueError("all encrypted chunks must belong to the Delta Object")

        # A submission transports only physical chunks introduced by this
        # Delta. A subset is intentional: a Delta-added ChunkID may already
        # be available from committed storage or an earlier pending staging.
        expected_chunk_ids = {
            chunk_ref.chunk_id for chunk_ref in self.delta.added_chunks
        }
        unexpected_chunk_ids = set(chunk_ids) - expected_chunk_ids
        if unexpected_chunk_ids:
            raise ValueError(
                "chunks must only contain ChunkIDs referenced by "
                "Delta.added_chunks"
            )


@dataclass(frozen=True, slots=True)
class VersionAdmissionReceipt:
    """Public result of Version admission."""

    object_id: str
    version_id: str
    sequence: int
    admitted_at: int
    status: VersionAdmissionStatus


@dataclass(frozen=True, slots=True)
class EncryptedChunkSubmissionReceipt:
    """Public result of encrypted chunk ingestion."""

    version_id: str
    submitted_chunk_ids: frozenset[str]
    accepted_chunk_count: int
    ciphertext_verified: bool
    availability_satisfied: bool
    forwarded_to_generation: bool
