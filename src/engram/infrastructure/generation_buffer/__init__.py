"""Filesystem-backed Generation Buffer infrastructure."""

from .journal import (
    GenerationJournalError,
    JournalBatchCommit,
    JournalConflictError,
    JournalCorruptedError,
    JournalScanResult,
    JournalTailNeedsRecoveryError,
    LocalGenerationJournal,
)
from .index import (
    GenerationBufferIndexError,
    IndexConflictError,
    IndexCorruptedError,
    SQLiteGenerationBufferIndex,
)
from .local_generation_buffer import (
    GenerationBufferConflictError,
    GenerationBufferCorruptedError,
    GenerationBufferError,
    GenerationBufferRecoveryRequiredError,
    LocalGenerationBuffer,
)
from .models import (
    BufferAppendResult,
    BufferRecord,
    BufferSnapshot,
    GenerationBufferState,
)

__all__ = [
    "GenerationBufferError",
    "GenerationBufferConflictError",
    "GenerationBufferCorruptedError",
    "GenerationBufferRecoveryRequiredError",
    "LocalGenerationBuffer",
    "BufferAppendResult",
    "BufferRecord",
    "BufferSnapshot",
    "GenerationBufferState",
    "GenerationBufferIndexError",
    "IndexConflictError",
    "IndexCorruptedError",
    "SQLiteGenerationBufferIndex",
    "GenerationJournalError",
    "JournalBatchCommit",
    "JournalConflictError",
    "JournalCorruptedError",
    "JournalScanResult",
    "JournalTailNeedsRecoveryError",
    "LocalGenerationJournal",
]
