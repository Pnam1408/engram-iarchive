from typing import Protocol

from engram.client.models import ClientObjectState


class ClientStateRepositoryConflict(Exception):
    """Raised when a ClientObjectState save/CAS precondition fails."""


class ClientStateRepository(Protocol):
    """Persistence contract for each Object's Client-side logical state."""

    def get(self, object_id: str) -> ClientObjectState | None:
        ...

    def save(self, state: ClientObjectState) -> None:
        """Atomically insert an initial state; reject an existing Object.

        Raise ClientStateRepositoryConflict if a state already exists.
        """
        ...

    def replace(
        self,
        state: ClientObjectState,
        expected_revision: int,
    ) -> None:
        """Atomically replace state iff its current revision matches.

        The persisted revision must become ``state.revision``. Implementations
        must compare and write in one transaction/atomic operation and raise
        ClientStateRepositoryConflict on a missing row or revision mismatch.
        """
        ...
