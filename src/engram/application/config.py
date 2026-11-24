from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class ApplicationConfig:
    """Configuration required to construct the current Application foundation."""

    metadata_path: Path

    def __post_init__(self) -> None:
        if not isinstance(self.metadata_path, (str, Path)):
            raise TypeError("metadata_path must be a str or Path")
        if not str(self.metadata_path).strip():
            raise ValueError("metadata_path must not be empty")
        object.__setattr__(self, "metadata_path", Path(self.metadata_path))
