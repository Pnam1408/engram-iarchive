from __future__ import annotations

import threading
from pathlib import Path
from uuid import UUID

from .local_generation_buffer import LocalGenerationBuffer


class GenerationBufferFactoryError(RuntimeError):
    """Base error raised by GenerationBufferFactory."""


class InvalidGenerationBufferIdError(GenerationBufferFactoryError, ValueError):
    """The supplied Generation ID is not a UUIDv4 string."""


class IncompleteGenerationBufferError(GenerationBufferFactoryError):
    """An existing Buffer directory is missing durable components."""


class GenerationBufferFactory:
    """Creates and reuses LocalGenerationBuffer instances under one root.

    Directory layout:
        root/
            <generation_id>/
                payload.dat
                journal.log
                index.sqlite3
                buffer_manifest.json

    One factory instance should be shared by the application process. It caches
    open buffers so two callers in the same process do not create independent
    SQLite connections for the same Generation.
    """

    _REQUIRED_FILES = frozenset(
        {
            "payload.dat",
            "journal.log",
            "index.sqlite3",
            "buffer_manifest.json",
        }
    )

    def __init__(self, root: str | Path) -> None:
        if root is None:
            raise TypeError("root is required")
        self._root = Path(root).expanduser().resolve()
        self._root.mkdir(parents=True, exist_ok=True)
        if not self._root.is_dir():
            raise NotADirectoryError(f"Generation Buffer root is not a directory: {self._root}")

        self._lock = threading.RLock()
        self._opened: dict[str, LocalGenerationBuffer] = {}

    @property
    def root(self) -> Path:
        return self._root

    def exists(self, generation_id: str) -> bool:
        """Return whether a Generation Buffer directory already exists.

        An existing non-directory path is an error rather than being reported
        as absent, because silently replacing it could destroy unrelated data.
        """
        generation_id = self._validate_generation_id(generation_id)
        directory = self._directory_for(generation_id)
        with self._lock:
            if directory.is_symlink():
                raise GenerationBufferFactoryError(
                    f"Generation Buffer directory must not be a symlink: {directory}"
                )
            if not directory.exists():
                return False
            if not directory.is_dir():
                raise GenerationBufferFactoryError(
                    f"Generation Buffer path exists but is not a directory: {directory}"
                )
            return True

    def open(self, generation_id: str) -> LocalGenerationBuffer:
        """Open an existing Buffer or create a new, empty one.

        A brand-new directory, or an existing empty directory left by an
        interrupted first-time initialization, can be initialized safely.
        A non-empty partial directory is rejected: missing files may represent
        lost durable state and must not be recreated automatically.
        """
        generation_id = self._validate_generation_id(generation_id)
        directory = self._directory_for(generation_id)

        with self._lock:
            cached = self._opened.get(generation_id)
            if cached is not None:
                return cached

            if directory.is_symlink():
                raise GenerationBufferFactoryError(
                    f"Generation Buffer directory must not be a symlink: {directory}"
                )

            if directory.exists():
                if not directory.is_dir():
                    raise GenerationBufferFactoryError(
                        f"Generation Buffer path is not a directory: {directory}"
                    )
                present = {item.name for item in directory.iterdir()}
                # An empty directory is safe to initialize: no Buffer component
                # has been written yet. Any non-empty incomplete directory is
                # ambiguous and therefore fails closed.
                if present and not self._REQUIRED_FILES.issubset(present):
                    missing = sorted(self._REQUIRED_FILES - present)
                    raise IncompleteGenerationBufferError(
                        f"Generation Buffer {generation_id} is incomplete; "
                        f"missing required files: {missing}"
                    )
            else:
                directory.mkdir(parents=False, exist_ok=False)

            buffer = LocalGenerationBuffer(self._root, generation_id)
            if buffer.generation_id != generation_id:
                # Defensive check in case the implementation contract changes.
                buffer.close()
                raise GenerationBufferFactoryError(
                    "LocalGenerationBuffer was initialized for an unexpected Generation"
                )
            self._opened[generation_id] = buffer
            return buffer

    def close(self, generation_id: str) -> None:
        """Close and evict one cached Buffer, allowing it to be reopened later."""
        generation_id = self._validate_generation_id(generation_id)
        with self._lock:
            buffer = self._opened.pop(generation_id, None)
            if buffer is not None:
                buffer.close()

    def close_all(self) -> None:
        """Close every cached Buffer. Call during orderly application shutdown."""
        with self._lock:
            opened = tuple(self._opened.values())
            self._opened.clear()
            for buffer in opened:
                buffer.close()

    def _directory_for(self, generation_id: str) -> Path:
        directory = self._root / generation_id
        # UUID validation prevents traversal, but retain an explicit containment
        # check as a defense against future changes to the identifier format.
        if directory.parent != self._root:
            raise GenerationBufferFactoryError("Generation Buffer path escapes its root")
        return directory

    @staticmethod
    def _validate_generation_id(generation_id: str) -> str:
        if not isinstance(generation_id, str):
            raise TypeError("generation_id must be a UUIDv4 string")
        try:
            parsed = UUID(generation_id)
        except (ValueError, TypeError, AttributeError) as exc:
            raise InvalidGenerationBufferIdError(
                "generation_id must be a valid UUIDv4 string"
            ) from exc
        if parsed.version != 4 or str(parsed) != generation_id:
            raise InvalidGenerationBufferIdError(
                "generation_id must be a canonical lowercase UUIDv4 string"
            )
        return generation_id
