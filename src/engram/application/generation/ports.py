"""Ports used by the application layer to interact with Generation storage."""

from __future__ import annotations

from typing import Iterable, Protocol, runtime_checkable

from engram.processing.artifacts import EncryptedChunk, GenerationPayload

from .models import (
    BufferAppendResultView,
    BufferRecordView,
    BufferSnapshotView,
)


@runtime_checkable
class GenerationBufferPort(Protocol):
    """Persistence contract for one Generation's append-only payload buffer.

    The application layer depends on this protocol rather than the local
    filesystem implementation. Implementations must preserve the semantics
    documented by each operation.
    """

    @property
    def generation_id(self) -> str:
        """UUIDv4 identifying the Generation owned by this buffer."""
        ...

    @property
    def state(self) -> str:
        """Current local-buffer state, distinct from GenerationStatus."""
        ...

    def append_batch(
        self,
        chunks: Iterable[EncryptedChunk],
    ) -> BufferAppendResultView:
        """Durably append one batch.

        The operation must be all-or-nothing at its commit boundary. An exact
        retry is idempotent; reuse of an identity with different serialized
        content must fail. A partially overlapping batch must not be silently
        accepted as a partial append.
        """
        ...

    def get_record(
        self,
        object_id: str,
        chunk_id: str,
    ) -> BufferRecordView | None:
        """Return the committed record for a logical chunk identity."""
        ...

    def get_record_by_id(self, record_id: str) -> BufferRecordView | None:
        """Return a committed record by its stable record UUID."""
        ...

    def iter_records(self) -> tuple[BufferRecordView, ...]:
        """Return committed records in payload order."""
        ...

    def get_snapshot(self) -> BufferSnapshotView:
        """Return a verified, internally consistent committed snapshot."""
        ...

    def read_payload(self) -> GenerationPayload:
        """Materialize the committed payload in the current payload format."""
        ...

    def seal(self) -> BufferSnapshotView:
        """Make the buffer immutable and return its final verified snapshot."""
        ...

    def recover(self) -> int:
        """Recover interrupted appends and rebuild derived indexes.

        Returns the number of uncommitted payload bytes removed. Committed
        journal data must never be discarded by recovery.
        """
        ...
