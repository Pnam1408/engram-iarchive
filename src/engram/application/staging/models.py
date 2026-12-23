from __future__ import annotations

from dataclasses import dataclass

from engram.processing.artifacts import EncryptedChunkRecord


@dataclass(frozen=True, slots=True)
class StagedRecord:
    chunk_id: str
    content_hash: bytes
    record_hash: bytes
    record_length: int
    record_file: str

    def __post_init__(self) -> None:
        if not self.chunk_id:
            raise ValueError("chunk_id must not be empty")

        if len(self.content_hash) != 32:
            raise ValueError("content_hash must be a SHA-256 digest")

        if len(self.record_hash) != 32:
            raise ValueError("record_hash must be a SHA-256 digest")

        if self.record_length < 0:
            raise ValueError("record_length must be non-negative")

        if not self.record_file:
            raise ValueError("record_file must not be empty")


@dataclass(frozen=True, slots=True)
class StagedSubmission:
    object_id: str
    version_id: str
    encrypted_chunk_root: bytes
    records: tuple[StagedRecord, ...]
    total_bytes: int
    completed_at: int

    def __post_init__(self) -> None:
        if not self.object_id:
            raise ValueError("object_id must not be empty")

        if not self.version_id:
            raise ValueError("version_id must not be empty")

        if len(self.encrypted_chunk_root) != 32:
            raise ValueError("encrypted_chunk_root must be a SHA-256 digest")

        if self.total_bytes < 0:
            raise ValueError("total_bytes must be non-negative")

        if self.completed_at < 0:
            raise ValueError("completed_at must be non-negative")

        chunk_ids = [record.chunk_id for record in self.records]
        if len(chunk_ids) != len(set(chunk_ids)):
            raise ValueError("StagedSubmission contains duplicate chunk IDs")

        expected_total = sum(record.record_length for record in self.records)
        if self.total_bytes != expected_total:
            raise ValueError("total_bytes does not match the sum of record lengths")


@dataclass(frozen=True, slots=True)
class VerifiedStagedChunk:
    record_bytes: bytes
    content_hash: bytes

    def __post_init__(self) -> None:
        if not isinstance(self.record_bytes, bytes):
            raise TypeError("record_bytes must be bytes")

        if not self.record_bytes:
            raise ValueError("record_bytes must not be empty")

        if not isinstance(self.content_hash, bytes):
            raise TypeError("content_hash must be bytes")

        if len(self.content_hash) != 32:
            raise ValueError("content_hash must be a SHA-256 digest")


@dataclass(frozen=True, slots=True)
class ResolvedStagedChunk:
    record: EncryptedChunkRecord
    content_hash: bytes

    def __post_init__(self) -> None:
        if not isinstance(self.record, EncryptedChunkRecord):
            raise TypeError("record must be an EncryptedChunkRecord")

        if not isinstance(self.content_hash, bytes):
            raise TypeError("content_hash must be bytes")

        if len(self.content_hash) != 32:
            raise ValueError("content_hash must be a SHA-256 digest")
