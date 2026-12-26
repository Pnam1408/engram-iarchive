"""Resolve plaintext chunk occurrences to Object-scoped logical ChunkIDs."""

from __future__ import annotations

from dataclasses import dataclass
from time import time_ns
from typing import Callable
from uuid import uuid4

from engram.application.ports import ApplicationPort
from engram.client.contracts import ClientChunkIndexRepository
from engram.client.models import (
    ChunkResolutionResult,
    ClientChunkStatus,
    NewChunk,
    ResolvedChunkOccurrence,
    UpdateRequest,
)
from engram.metadata.logical.models import Chunk as LogicalChunk
from engram.processing.contracts import Chunker


class ChunkResolutionError(RuntimeError):
    """Base error raised while resolving an update's plaintext chunks."""


class ChunkResolutionIntegrityError(ChunkResolutionError):
    """A dependency returned metadata inconsistent with the requested identity."""


@dataclass(frozen=True, slots=True)
class _ResolvedIdentity:
    chunk_id: str


class ChunkResolutionService:
    """Resolve chunked input without persisting Client state.

    Lookup order: this invocation's identity cache, Client-local index,
    Application's published dedup index, then a newly generated ChunkID.

    APPEND requests carry only appended bytes in ``request.data``. A
    SPARSE_UPDATE request carries the complete replacement Object content.
    In either case, the supplied bytes are the complete input to the chunker;
    this service does not fetch or concatenate Object data.
    """

    def __init__(
        self,
        chunker: Chunker,
        client_chunk_index: ClientChunkIndexRepository,
        application: ApplicationPort,
        *,
        chunk_id_factory: Callable[[], str] | None = None,
        clock_ms: Callable[[], int] | None = None,
    ) -> None:
        if chunker is None:
            raise TypeError("chunker is required")
        if client_chunk_index is None:
            raise TypeError("client_chunk_index is required")
        if application is None:
            raise TypeError("application is required")
        if not callable(getattr(chunker, "chunk", None)):
            raise TypeError("chunker must provide chunk()")
        if not callable(getattr(client_chunk_index, "get", None)):
            raise TypeError("client_chunk_index must provide get()")
        if not callable(getattr(application, "lookup_chunk_dedup", None)):
            raise TypeError("application must provide lookup_chunk_dedup()")

        self._chunker = chunker
        self._client_chunk_index = client_chunk_index
        self._application = application
        self._chunk_id_factory = chunk_id_factory or (lambda: str(uuid4()))
        self._clock_ms = clock_ms or (lambda: time_ns() // 1_000_000)

    def resolve(self, request: UpdateRequest) -> ChunkResolutionResult:
        """Resolve one update request into ordered occurrences and new chunks."""
        if not isinstance(request, UpdateRequest):
            raise TypeError("request must be an UpdateRequest")

        # UpdateRequest.data already has strategy-specific semantics:
        # APPEND = appended bytes; SPARSE_UPDATE = complete new Object bytes.
        processing_chunks = self._chunker.chunk(request.data)

        resolved_by_identity: dict[tuple[bytes, int], _ResolvedIdentity] = {}
        occurrences: list[ResolvedChunkOccurrence] = []
        new_chunks: list[NewChunk] = []

        for processing_chunk in processing_chunks:
            content_hash = bytes.fromhex(processing_chunk.sha256)
            plaintext_size = processing_chunk.size
            identity = (content_hash, plaintext_size)

            resolved = resolved_by_identity.get(identity)
            if resolved is None:
                resolved = self._lookup_existing(
                    object_id=request.object_id,
                    content_hash=content_hash,
                    plaintext_size=plaintext_size,
                )

                if resolved is None:
                    logical_chunk = LogicalChunk(
                        object_id=request.object_id,
                        chunk_id=self._chunk_id_factory(),
                        content_hash=content_hash,
                        plaintext_size=plaintext_size,
                        created_at=self._clock_ms(),
                    )
                    new_chunks.append(
                        NewChunk(
                            chunk_metadata=logical_chunk,
                            plaintext_chunk=processing_chunk,
                        )
                    )
                    resolved = _ResolvedIdentity(chunk_id=logical_chunk.chunk_id)

                resolved_by_identity[identity] = resolved

            occurrences.append(
                ResolvedChunkOccurrence(
                    chunk_id=resolved.chunk_id,
                    source_index=processing_chunk.index,
                    source_offset=processing_chunk.offset,
                    plaintext_size=plaintext_size,
                )
            )

        return ChunkResolutionResult(
            occurrences=tuple(occurrences),
            new_chunks=tuple(new_chunks),
        )

    def _lookup_existing(
        self,
        *,
        object_id: str,
        content_hash: bytes,
        plaintext_size: int,
    ) -> _ResolvedIdentity | None:
        local_entry = self._client_chunk_index.get(
            object_id,
            content_hash,
            plaintext_size,
        )
        if local_entry is not None:
            if (
                local_entry.object_id != object_id
                or local_entry.content_hash != content_hash
                or local_entry.plaintext_size != plaintext_size
            ):
                raise ChunkResolutionIntegrityError(
                    "Client Chunk index returned an entry for a different identity"
                )
            if local_entry.status not in (
                ClientChunkStatus.PENDING,
                ClientChunkStatus.COMMITTED,
            ):
                raise ChunkResolutionIntegrityError(
                    "Client Chunk index returned a non-reusable entry"
                )
            return _ResolvedIdentity(chunk_id=local_entry.chunk_id)

        application_chunk_id = self._application.lookup_chunk_dedup(
            object_id,
            content_hash,
            plaintext_size,
        )
        if application_chunk_id is not None:
            return _ResolvedIdentity(chunk_id=application_chunk_id)

        return None
