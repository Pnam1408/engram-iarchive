from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from engram.processing.storage import FilesystemStorageConfig
from engram.zk.shard_post import ShardPoStCircuitConfig


@dataclass(frozen=True, slots=True)
class ApplicationConfig:
    """Configuration required to construct the current Application foundation."""

    local_storage_config: FilesystemStorageConfig
    network_circuit_config: ShardPoStCircuitConfig

    metadata_path: Path
    generation_buffer_path: Path
    submission_staging_path: Path
    verifier_artifact_root: Path

    data_shards: int = 4
    total_shards: int = 6

    def __post_init__(self) -> None:
        if not isinstance(self.metadata_path, (str, Path)):
            raise TypeError("metadata_path must be a str or Path")

        if not str(self.metadata_path).strip():
            raise ValueError("metadata_path must not be empty")

        metadata_path = Path(self.metadata_path)
        object.__setattr__(self, "metadata_path", metadata_path)

        staging_path = self.submission_staging_path

        if staging_path is None:
            staging_path = metadata_path.parent / (
                f"{metadata_path.name}.submission-staging"
            )
        elif not isinstance(staging_path, (str, Path)):
            raise TypeError("submission_staging_path must be a str or Path")

        if not str(staging_path).strip():
            raise ValueError("submission_staging_path must not be empty")

        object.__setattr__(
            self,
            "submission_staging_path",
            Path(staging_path),
        )
