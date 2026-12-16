"""Immutable data contracts for the persistent Generation Buffer."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID


_HASH_SIZE = 32
_SHA256_HEX_LENGTH = 64


class GenerationBufferState(StrEnum):
    """Local buffer state; deliberately separate from GenerationStatus."""

    OPEN = "OPEN"
    SEALED = "SEALED"
    RECOVERY_REQUIRED = "RECOVERY_REQUIRED"
    CORRUPTED = "CORRUPTED"


def _validate_uuid4(value: str, field_name: str) -> None:
    if not isinstance(value, str) or not value:
        raise TypeError(f"{field_name} must be a non-empty UUID string")
    try:
        parsed = UUID(value)
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValueError(f"{field_name} must be a valid UUIDv4") from exc
    if parsed.version != 4:
        raise ValueError(f"{field_name} must be a UUIDv4")


def _validate_non_empty_string(value: str, field_name: str) -> None:
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string")
    if not value:
        raise ValueError(f"{field_name} must not be empty")


def _validate_integer(value: int, field_name: str, *, minimum: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field_name} must be an integer")
    if value < minimum:
        qualifier = "positive" if minimum == 1 else "non-negative"
        raise ValueError(f"{field_name} must be {qualifier}")


def _validate_digest(value: bytes, field_name: str) -> None:
    if not isinstance(value, bytes):
        raise TypeError(f"{field_name} must be bytes")
    if len(value) != _HASH_SIZE:
        raise ValueError(f"{field_name} must contain exactly {_HASH_SIZE} bytes")


@dataclass(frozen=True, slots=True)
class BufferRecord:
    """Location and commitment for one serialized EncryptedChunk record."""

    generation_id: str
    record_id: str
    record_index: int
    object_id: str
    chunk_id: str
    offset: int
    length: int
    record_hash: bytes

    def __post_init__(self) -> None:
        _validate_uuid4(self.generation_id, "generation_id")
        _validate_uuid4(self.record_id, "record_id")
        _validate_integer(self.record_index, "record_index", minimum=0)
        _validate_non_empty_string(self.object_id, "object_id")
        _validate_uuid4(self.chunk_id, "chunk_id")
        _validate_integer(self.offset, "offset", minimum=0)
        _validate_integer(self.length, "length", minimum=1)
        _validate_digest(self.record_hash, "record_hash")


@dataclass(frozen=True, slots=True)
class BufferSnapshot:
    """Consistent, offset-ordered view of a Generation Buffer."""

    generation_id: str
    state: GenerationBufferState
    entry_count: int
    payload_size: int
    payload_sha256: str
    format_version: int
    records: tuple[BufferRecord, ...]

    def __post_init__(self) -> None:
        _validate_uuid4(self.generation_id, "generation_id")
        if not isinstance(self.state, GenerationBufferState):
            raise TypeError("state must be a GenerationBufferState")
        _validate_integer(self.entry_count, "entry_count", minimum=0)
        _validate_integer(self.payload_size, "payload_size", minimum=0)
        _validate_integer(self.format_version, "format_version", minimum=1)
        if not isinstance(self.payload_sha256, str):
            raise TypeError("payload_sha256 must be a hexadecimal string")
        if (
            len(self.payload_sha256) != _SHA256_HEX_LENGTH
            or any(char not in "0123456789abcdef" for char in self.payload_sha256)
        ):
            raise ValueError("payload_sha256 must be a lowercase SHA-256 hex digest")
        if not isinstance(self.records, tuple):
            raise TypeError("records must be a tuple")
        if any(not isinstance(record, BufferRecord) for record in self.records):
            raise TypeError("records must contain only BufferRecord values")
        if self.entry_count != len(self.records):
            raise ValueError("entry_count does not match records")

        expected_offset = 0
        identities: set[tuple[str, str]] = set()
        record_ids: set[str] = set()
        for expected_index, record in enumerate(self.records):
            if record.generation_id != self.generation_id:
                raise ValueError("record belongs to a different Generation")
            if record.record_index != expected_index:
                raise ValueError("record_index values must be contiguous from zero")
            if record.offset != expected_offset:
                raise ValueError("records must be ordered, contiguous, and non-overlapping")
            identity = (record.object_id, record.chunk_id)
            if identity in identities:
                raise ValueError("a logical chunk may appear only once per Generation")
            if record.record_id in record_ids:
                raise ValueError("record_id values must be unique")
            identities.add(identity)
            record_ids.add(record.record_id)
            expected_offset += record.length
        if expected_offset != self.payload_size:
            raise ValueError("payload_size does not match the sum of record lengths")
        if self.entry_count == 0 and self.payload_sha256 != hashlib.sha256(b"").hexdigest():
            raise ValueError("an empty buffer must use the SHA-256 digest of empty bytes")


@dataclass(frozen=True, slots=True)
class BufferAppendResult:
    """Outcome of one atomic append_batch call.

    ``records`` contains one result for every input identity, in input order.
    Existing identical records count as duplicates; conflicting content is an
    error and must cause the entire batch to be rejected by the implementation.
    """

    generation_id: str
    records: tuple[BufferRecord, ...]
    appended_count: int
    duplicate_count: int

    def __post_init__(self) -> None:
        _validate_uuid4(self.generation_id, "generation_id")
        if not isinstance(self.records, tuple):
            raise TypeError("records must be a tuple")
        if any(not isinstance(record, BufferRecord) for record in self.records):
            raise TypeError("records must contain only BufferRecord values")
        _validate_integer(self.appended_count, "appended_count", minimum=0)
        _validate_integer(self.duplicate_count, "duplicate_count", minimum=0)
        if self.appended_count + self.duplicate_count != len(self.records):
            raise ValueError("append and duplicate counts must account for every record")
        if any(record.generation_id != self.generation_id for record in self.records):
            raise ValueError("all result records must belong to generation_id")
