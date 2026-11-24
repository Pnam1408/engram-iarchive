from dataclasses import dataclass


from engram.metadata.logical.models import Chunk as LogicalChunk
from engram.processing.artifacts import Chunk as ProcessingChunk



@dataclass(frozen=True, slots=True)
class NewChunk:
    """Logical Chunk metadata paired with its plaintext Processing artifact."""


    chunk_metadata: LogicalChunk
    plaintext_chunk: ProcessingChunk

    def __post_init__(self) -> None:
        if not isinstance(self.chunk_metadata, LogicalChunk):
            raise TypeError("chunk_metadata must be a LogicalChunk")
        if not isinstance(self.plaintext_chunk, ProcessingChunk):
            raise TypeError("plaintext_chunk must be a ProcessingChunk")
        if self.chunk_metadata.plaintext_size != self.plaintext_chunk.size:
            raise ValueError("logical plaintext_size does not match Processing chunk size")
        if self.chunk_metadata.content_hash != bytes.fromhex(self.plaintext_chunk.sha256):
            raise ValueError("logical content_hash does not match Processing chunk sha256")
