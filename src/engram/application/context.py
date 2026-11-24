from __future__ import annotations

from dataclasses import dataclass, field

from engram.metadata.database import MetadataDB
from .services.version_commit import VersionCommitCoordinator


@dataclass(slots=True)
class ApplicationContext:
    """Owns the runtime dependencies created for one Application instance."""

    db: MetadataDB
    version_commit: VersionCommitCoordinator
    _closed: bool = field(default=False, init=False, repr=False)

    @property
    def is_closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        if self._closed:
            return
        self.db.close()
        self._closed = True

    def __enter__(self) -> ApplicationContext:
        if self._closed:
            raise RuntimeError("ApplicationContext is closed")
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> bool:
        self.close()
        return False
