"""Application-owned structural views of Generation Buffer results.

These protocols intentionally describe the data shape without importing
infrastructure implementations or their concrete dataclasses.
"""

from __future__ import annotations

from typing import Protocol


class BufferRecordView(Protocol):
    generation_id: str
    record_id: str
    record_index: int
    object_id: str
    chunk_id: str
    offset: int
    length: int
    record_hash: bytes


class BufferSnapshotView(Protocol):
    generation_id: str
    state: str
    entry_count: int
    payload_size: int
    payload_sha256: str
    format_version: int
    records: tuple[BufferRecordView, ...]


class BufferAppendResultView(Protocol):
    generation_id: str
    records: tuple[BufferRecordView, ...]
    appended_count: int
    duplicate_count: int
