from __future__ import annotations

from dataclasses import dataclass

from engram.application.services.encrypted_chunk_ingestion import (
    EncryptedChunkIngestionResult,
)
from engram.application.generation.workflow import GenerationWorkflowResult
from engram.application.generation.lifecycle import GenerationLifecycleResult
from engram.application.version.lifecycle import (
    PendingVersionCommitResult,
    PendingVersionStorageResult,
)


@dataclass(frozen=True, slots=True)
class ObjectReconciliationResult:
    storage: PendingVersionStorageResult
    commit: PendingVersionCommitResult


@dataclass(frozen=True, slots=True)
class ApplicationIngestionResult:
    ingestion: EncryptedChunkIngestionResult
    lifecycle: GenerationLifecycleResult | None = None
    generation_processing: GenerationProcessingResult | None = None
    reconciliation: ObjectReconciliationResult | None = None

    def __post_init__(self) -> None:
        if self.generation_processing is not None and self.lifecycle is None:
            raise ValueError(
                "generation_processing requires a Generation lifecycle result"
            )
        if self.reconciliation is not None and self.ingestion.forwarded_to_generation:
            raise ValueError(
                "direct Object reconciliation is not used after Generation forwarding"
            )


@dataclass(frozen=True, slots=True)
class GenerationProcessingResult:
    workflow: GenerationWorkflowResult
    storage: PendingVersionStorageResult | None
    commits: tuple[PendingVersionCommitResult, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.commits, tuple):
            raise TypeError("commits must be a tuple")

        if self.storage is None and self.commits:
            raise ValueError(
                "commits must be empty when storage reconciliation did not run"
            )

        if self.storage is not None:
            expected = set(self.storage.affected_object_ids)
            actual = {result.object_id for result in self.commits}

            if actual != expected:
                raise ValueError("commit results must cover all affected Objects")
