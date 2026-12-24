import hashlib
from uuid import uuid4

import pytest

from engram.client.models import (
    ChunkResolutionResult,
    NewChunk,
    ResolvedChunkOccurrence,
)
from engram.metadata.logical.models import Chunk as LogicalChunk
from engram.processing.artifacts import Chunk as ProcessingChunk


def _new_chunk(*, data: bytes = b"abc", index: int = 0, offset: int = 0) -> NewChunk:
    digest = hashlib.sha256(data).digest()
    processing = ProcessingChunk(
        index=index,
        offset=offset,
        size=len(data),
        sha256=digest.hex(),
        data=data,
    )
    logical = LogicalChunk(
        object_id="object-1",
        chunk_id=str(uuid4()),
        content_hash=digest,
        plaintext_size=len(data),
        created_at=1,
    )
    return NewChunk(chunk_metadata=logical, plaintext_chunk=processing)


def test_resolution_result_accepts_repeated_occurrence_of_new_chunk() -> None:
    new_chunk = _new_chunk()
    chunk_id = new_chunk.chunk_metadata.chunk_id

    result = ChunkResolutionResult(
        occurrences=(
            ResolvedChunkOccurrence(chunk_id, 0, 0, 3),
            ResolvedChunkOccurrence(chunk_id, 1, 3, 3),
        ),
        new_chunks=(new_chunk,),
    )

    assert result.occurrence_count == 2
    assert result.unique_chunk_ids == frozenset({chunk_id})
    assert result.reused_chunk_ids == frozenset()


def test_resolution_result_allows_reuse_only_result() -> None:
    chunk_id = str(uuid4())
    result = ChunkResolutionResult(
        occurrences=(ResolvedChunkOccurrence(chunk_id, 0, 0, 3),),
        new_chunks=(),
    )

    assert result.reused_chunk_ids == frozenset({chunk_id})


def test_resolution_result_allows_empty_input() -> None:
    result = ChunkResolutionResult(occurrences=(), new_chunks=())
    assert result.occurrence_count == 0


def test_resolution_result_rejects_unreferenced_new_chunk() -> None:
    new_chunk = _new_chunk()
    with pytest.raises(ValueError, match="referenced by an occurrence"):
        ChunkResolutionResult(occurrences=(), new_chunks=(new_chunk,))


def test_resolution_result_rejects_non_contiguous_source_ranges() -> None:
    with pytest.raises(ValueError, match="contiguous"):
        ChunkResolutionResult(
            occurrences=(
                ResolvedChunkOccurrence(str(uuid4()), 0, 1, 3),
            ),
            new_chunks=(),
        )


def test_resolution_result_rejects_out_of_order_occurrences() -> None:
    with pytest.raises(ValueError, match="ordered by source_index"):
        ChunkResolutionResult(
            occurrences=(
                ResolvedChunkOccurrence(str(uuid4()), 1, 0, 3),
                ResolvedChunkOccurrence(str(uuid4()), 0, 3, 3),
            ),
            new_chunks=(),
        )


def test_resolution_result_rejects_new_chunk_with_mismatched_source_range() -> None:
    new_chunk = _new_chunk(index=0, offset=0)
    with pytest.raises(ValueError, match="match at least one occurrence"):
        ChunkResolutionResult(
            occurrences=(
                ResolvedChunkOccurrence(
                    new_chunk.chunk_metadata.chunk_id, 0, 0, 2
                ),
            ),
            new_chunks=(new_chunk,),
        )
