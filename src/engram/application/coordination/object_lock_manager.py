from __future__ import annotations

from threading import Lock


class ObjectLockManager:
    """
    Provides process-local locks keyed by Object ID.

    Operations on the same Object are serialized, while operations on
    different Objects can proceed concurrently.

    This implementation does not provide cross-process coordination.
    """

    def __init__(self) -> None:
        self._guard = Lock()
        self._locks: dict[str, Lock] = {}

    def lock_for(self, object_id: str) -> Lock:
        if not isinstance(object_id, str) or not object_id:
            raise ValueError("object_id must be a non-empty string")

        with self._guard:
            lock = self._locks.get(object_id)

            if lock is None:
                lock = Lock()
                self._locks[object_id] = lock

            return lock
