"""Registry for locally provisioned, shared Powers of Tau artifacts.

The registry never downloads ceremony files. Operators provision the file,
then register its immutable provenance and expected SHA-256 digest.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re

from engram.processing.exceptions import InvalidArtifactError

_SHA256 = re.compile(r"^[0-9a-f]{64}$")


class PowersOfTauError(InvalidArtifactError):
    """Base class for Powers of Tau registry errors."""


class PowersOfTauNotFoundError(PowersOfTauError):
    """The requested local ceremony artifact is not registered or absent."""


class PowersOfTauIntegrityError(PowersOfTauError):
    """A ceremony artifact fails provenance or integrity validation."""


@dataclass(frozen=True, slots=True)
class PowersOfTauManifest:
    ceremony_id: str
    curve: str
    power: int
    file_name: str
    sha256: str
    source_repository: str
    source_url: str

    def __post_init__(self) -> None:
        for field in ("ceremony_id", "curve", "file_name", "source_repository", "source_url"):
            value = getattr(self, field)
            if not isinstance(value, str) or not value.strip():
                raise PowersOfTauError(f"{field} must be a non-empty string")
        if self.curve.lower() not in {"bn128", "bn254"}:
            raise PowersOfTauError("only BN128/BN254 Powers of Tau is supported")
        if type(self.power) is not int or self.power < 1:
            raise PowersOfTauError("power must be a positive integer")
        if Path(self.file_name).name != self.file_name or self.file_name in {".", ".."}:
            raise PowersOfTauError("file_name must be a single path component")
        if not _SHA256.fullmatch(self.sha256):
            raise PowersOfTauError("sha256 must be lowercase SHA-256 hex")

    def to_dict(self) -> dict[str, object]:
        return {
            "ceremony_id": self.ceremony_id,
            "curve": self.curve.lower(),
            "power": self.power,
            "file_name": self.file_name,
            "sha256": self.sha256,
            "source_repository": self.source_repository,
            "source_url": self.source_url,
        }


@dataclass(frozen=True, slots=True)
class ResolvedPowersOfTau:
    manifest: PowersOfTauManifest
    path: Path


class PowersOfTauRegistry:
    """Resolve and hash-check shared `.ptau` files by ceremony identifier."""

    def __init__(self, root: str | Path) -> None:
        self._root = Path(root).expanduser().resolve()

    def resolve(self, manifest: PowersOfTauManifest) -> ResolvedPowersOfTau:
        if not isinstance(manifest, PowersOfTauManifest):
            raise PowersOfTauError("manifest must be PowersOfTauManifest")
        path = self._root / manifest.file_name
        if path.is_symlink() or not path.is_file():
            raise PowersOfTauNotFoundError(
                f"Powers of Tau file is missing or unsafe: {manifest.file_name}"
            )
        digest_builder = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest_builder.update(block)
        digest = digest_builder.hexdigest()
        if digest != manifest.sha256:
            raise PowersOfTauIntegrityError("Powers of Tau SHA-256 mismatch")
        return ResolvedPowersOfTau(manifest=manifest, path=path)

    @staticmethod
    def load_manifest(path: str | Path) -> PowersOfTauManifest:
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            return PowersOfTauManifest(**data)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise PowersOfTauError("cannot load Powers of Tau manifest") from exc
