from typing import Protocol

from engram.client.models import ClientObjectState


class ClientStateRepositoryConflict(Exception):
    """Raised when a ClientObjectState compare-and-swap precondition fails."""


class ClientStateRepository(Protocol):
    """Persistence contract for each Object's Client-side logical state."""

    def get(self, object_id: str) -> ClientObjectState | None:
        ...

    def save(self, state: ClientObjectState) -> None:
        """Persist an initial state; implementations should reject accidental overwrite."""
        ...

    def replace(
        self,
        state: ClientObjectState,
        expected_head_version_id: str | None,
    ) -> None:
        """Atomically replace state if its current logical head matches expectation.

        ``expected_head_version_id`` is the current *logical* head (last pending
        Version when present, otherwise committed head), not necessarily the
        committed head. Implementations should raise ClientStateRepositoryConflict
        when this compare-and-swap precondition does not hold.
        """
        ...
