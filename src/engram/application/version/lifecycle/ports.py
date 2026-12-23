from __future__ import annotations

from typing import Protocol


class GenerationManifestEntryReader(Protocol):
    def list_for_generation(self, generation_id: str) -> tuple[object, ...]: ...


class PendingVersionReader(Protocol):
    def list_for_object(
        self, object_id: str, *, start_sequence: int = 1, limit: int | None = None
    ) -> tuple[object, ...]: ...


class PendingVersionStatusWriter(Protocol):
    def update_status(
        self,
        object_id: str,
        sequence: int,
        *,
        storage_status=None,
        batch,
    ) -> object: ...


class ObjectReader(Protocol):
    def get(self, object_id: str) -> object | None: ...


class PendingPhysicalReadinessEvaluator(Protocol):
    def evaluate_pending(self, object_id: str, sequence: int) -> object: ...


class ObjectLockProvider(Protocol):
    def lock_for(self, object_id: str): ...


class PendingVersionRepositoryPort(
    PendingVersionReader,
    PendingVersionStatusWriter,
    Protocol,
):
    """Combined read/write contract required by the coordinator."""
