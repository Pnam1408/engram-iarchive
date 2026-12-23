from __future__ import annotations

from .models import ResolvedStagedChunk
from engram.metadata.logical.models import Chunk


class ChunkMetadataFactory:
    @staticmethod
    def build(
        resolved: ResolvedStagedChunk,
        *,
        created_at: int,
    ) -> Chunk:
        if (
            isinstance(created_at, bool)
            or not isinstance(created_at, int)
            or created_at <= 0
        ):
            raise ValueError("created_at must be a positive integer")

        record = resolved.record

        return Chunk(
            object_id=record.object_id,
            chunk_id=record.chunk_id,
            content_hash=resolved.content_hash,
            plaintext_size=record.plaintext_size,
            created_at=created_at,
        )
