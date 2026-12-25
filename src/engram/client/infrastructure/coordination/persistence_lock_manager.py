from __future__ import annotations

from threading import RLock


class ClientPersistenceLockManager:
    """Process-local per-Object locks shared by Client persistence repositories.

    This lock manager is deliberately separate from ClientObjectLockManager:
    repository methods may be called while the application workflow already
    holds its Object lock. A re-entrant persistence lock avoids self-deadlock
    when repository operations are composed inside a larger Client operation.

    All repository instances targeting the same Client MetadataDB must share
    one instance of this manager for in-process compare-and-swap guarantees.
    It does not provide cross-process coordination.
    """

    def __init__(self) -> None:
        self._guard = RLock()
        self._locks: dict[str, RLock] = {}

    def lock_for(self, object_id: str) -> RLock:
        if not isinstance(object_id, str) or not object_id:
            raise ValueError("object_id must be a non-empty string")
        with self._guard:
            lock = self._locks.get(object_id)
            if lock is None:
                lock = RLock()
                self._locks[object_id] = lock
            return lock


_MANAGER_INIT_LOCK = RLock()


def shared_client_persistence_lock_manager(db) -> ClientPersistenceLockManager:
    """Return the process-local persistence lock manager attached to one DB."""
    with _MANAGER_INIT_LOCK:
        manager = getattr(db, "_client_persistence_lock_manager", None)
        if manager is None:
            manager = ClientPersistenceLockManager()
            setattr(db, "_client_persistence_lock_manager", manager)
        if not isinstance(manager, ClientPersistenceLockManager):
            raise TypeError("MetadataDB has an invalid Client persistence lock manager")
        return manager
