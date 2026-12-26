from __future__ import annotations

import hashlib
import json
import os
import shutil
import uuid
from pathlib import Path
from typing import Any

from engram.processing.artifacts import EncryptedChunk


class PreparedSubmissionStoreConflict(Exception):
    """An immutable VersionID already has different persisted payload bytes."""


class PreparedSubmissionStoreIntegrityError(Exception):
    """A prepared submission bundle is incomplete or fails integrity checks."""


class LocalPreparedSubmissionStore:
    """Durable filesystem store for immutable encrypted Client payloads.

    Layout:
        root/
          .tmp/<uuid>/{chunks/*.ciphertext, manifest.json}
          <sha256(object_id)>/<sha256(version_id)>/
            chunks/*.ciphertext
            manifest.json

    Ciphertext is stored as raw binary. The JSON manifest contains only
    non-secret descriptors and integrity hashes; no plaintext or key material.
    """

    MANIFEST_FILENAME = "manifest.json"
    CHUNKS_DIRECTORY = "chunks"
    FORMAT_VERSION = 1
    MANIFEST_STATUS = "COMPLETE"

    def __init__(self, root: str | Path) -> None:
        self._root = Path(root)
        self._temporary_root = self._root / ".tmp"
        self._root.mkdir(parents=True, exist_ok=True)
        self._temporary_root.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _identifier(value: str, field: str) -> str:
        if not isinstance(value, str) or not value:
            raise ValueError(f"{field} must be a non-empty string")
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    def _final_path(self, object_id: str, version_id: str) -> Path:
        return (
            self._root
            / self._identifier(object_id, "object_id")
            / self._identifier(version_id, "version_id")
        )

    def _temporary_path(self, temporary_id: str) -> Path:
        try:
            normalized = str(uuid.UUID(temporary_id))
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError("Invalid temporary_id") from exc
        return self._temporary_root / normalized

    @staticmethod
    def _chunk_filename(chunk_id: str) -> str:
        if not isinstance(chunk_id, str) or not chunk_id:
            raise ValueError("chunk_id must be a non-empty string")
        return hashlib.sha256(chunk_id.encode("utf-8")).hexdigest() + ".ciphertext"

    @staticmethod
    def _fsync_file(path: Path) -> None:
        with path.open("rb") as stream:
            os.fsync(stream.fileno())

    @staticmethod
    def _fsync_directory(path: Path) -> None:
        # Directory handles are not supported by the standard Windows API.
        if os.name == "nt":
            return
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    @staticmethod
    def _write_new_file(path: Path, data: bytes) -> None:
        if not isinstance(data, bytes):
            raise TypeError("data must be bytes")
        with path.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())

    @staticmethod
    def _serialize_manifest(payload: dict[str, Any]) -> bytes:
        return json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")

    def save(
        self,
        object_id: str,
        version_id: str,
        chunks: tuple[EncryptedChunk, ...],
        encrypted_chunk_root: bytes,
    ) -> dict[str, Any]:
        """Persist an exact immutable ciphertext set and return its manifest.

        Repeated identical saves are idempotent. A different payload for the
        same ObjectID/VersionID raises PreparedSubmissionStoreConflict.
        """
        self._identifier(object_id, "object_id")
        self._identifier(version_id, "version_id")
        if not isinstance(chunks, tuple):
            raise TypeError("chunks must be a tuple")
        if not isinstance(encrypted_chunk_root, bytes) or len(encrypted_chunk_root) != 32:
            raise ValueError("encrypted_chunk_root must be 32 bytes")

        seen: set[str] = set()
        descriptors: list[dict[str, Any]] = []
        for chunk in chunks:
            if not isinstance(chunk, EncryptedChunk):
                raise TypeError("chunks must contain EncryptedChunk values")
            if chunk.object_id != object_id:
                raise ValueError("all chunks must belong to object_id")
            if chunk.chunk_id in seen:
                raise ValueError("duplicate chunk_id")
            seen.add(chunk.chunk_id)
            descriptors.append({
                "chunk_id": chunk.chunk_id,
                "algorithm": chunk.algorithm,
                "key_id": chunk.key_id,
                "nonce": chunk.nonce.hex(),
                "aad_version": chunk.aad_version,
                "plaintext_size": chunk.plaintext_size,
                "plaintext_sha256": chunk.plaintext_sha256,
                "ciphertext_size": len(chunk.ciphertext),
                "ciphertext_sha256": hashlib.sha256(chunk.ciphertext).hexdigest(),
                "ciphertext_file": f"{self.CHUNKS_DIRECTORY}/{self._chunk_filename(chunk.chunk_id)}",
            })

        manifest = {
            "format_version": self.FORMAT_VERSION,
            "status": self.MANIFEST_STATUS,
            "object_id": object_id,
            "version_id": version_id,
            "encrypted_chunk_root": encrypted_chunk_root.hex(),
            "chunk_count": len(descriptors),
            "total_ciphertext_bytes": sum(item["ciphertext_size"] for item in descriptors),
            "chunks": descriptors,
        }
        final_path = self._final_path(object_id, version_id)
        if final_path.exists():
            existing = self._read_and_validate_manifest(object_id, version_id)
            if existing != manifest:
                raise PreparedSubmissionStoreConflict(
                    "Existing prepared payload differs for this VersionID"
                )
            # Also verify actual bytes before accepting idempotency.
            self.load(object_id, version_id)
            return existing

        temporary_id = str(uuid.uuid4())
        temporary_path = self._temporary_path(temporary_id)
        temporary_path.mkdir(parents=False, exist_ok=False)
        chunks_path = temporary_path / self.CHUNKS_DIRECTORY
        chunks_path.mkdir()
        self._fsync_directory(temporary_path)
        self._fsync_directory(self._temporary_root)

        try:
            for chunk in chunks:
                filename = self._chunk_filename(chunk.chunk_id)
                self._write_new_file(chunks_path / filename, chunk.ciphertext)
            self._fsync_directory(chunks_path)

            manifest_bytes = self._serialize_manifest(manifest)
            self._write_new_file(temporary_path / self.MANIFEST_FILENAME, manifest_bytes)
            self._fsync_directory(temporary_path)

            final_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                # Atomic publication: temp and final are beneath the same root.
                os.rename(temporary_path, final_path)
            except FileExistsError:
                existing = self._read_and_validate_manifest(object_id, version_id)
                if existing != manifest:
                    raise PreparedSubmissionStoreConflict(
                        "Concurrent save published different payload for VersionID"
                    )
                self.load(object_id, version_id)
                return existing

            self._fsync_directory(final_path.parent)
            self._fsync_directory(self._temporary_root)
            return manifest
        finally:
            if temporary_path.exists():
                shutil.rmtree(temporary_path)
                self._fsync_directory(self._temporary_root)

    def _read_and_validate_manifest(
        self,
        object_id: str,
        version_id: str,
    ) -> dict[str, Any]:
        path = self._final_path(object_id, version_id)
        try:
            raw = (path / self.MANIFEST_FILENAME).read_bytes()
            payload = json.loads(raw.decode("utf-8"))
        except FileNotFoundError as exc:
            raise PreparedSubmissionStoreIntegrityError(
                "Prepared submission bundle or manifest is missing"
            ) from exc
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PreparedSubmissionStoreIntegrityError(
                "Prepared submission manifest is malformed"
            ) from exc

        if not isinstance(payload, dict):
            raise PreparedSubmissionStoreIntegrityError("Manifest must be an object")
        if payload.get("format_version") != self.FORMAT_VERSION:
            raise PreparedSubmissionStoreIntegrityError("Unsupported manifest format")
        if payload.get("status") != self.MANIFEST_STATUS:
            raise PreparedSubmissionStoreIntegrityError("Manifest is not COMPLETE")
        if payload.get("object_id") != object_id or payload.get("version_id") != version_id:
            raise PreparedSubmissionStoreIntegrityError("Manifest identity mismatch")
        root_hex = payload.get("encrypted_chunk_root")
        try:
            root = bytes.fromhex(root_hex)
        except (TypeError, ValueError) as exc:
            raise PreparedSubmissionStoreIntegrityError("Invalid encrypted chunk root") from exc
        if len(root) != 32:
            raise PreparedSubmissionStoreIntegrityError("Invalid encrypted chunk root length")

        descriptors = payload.get("chunks")
        if not isinstance(descriptors, list):
            raise PreparedSubmissionStoreIntegrityError("Manifest chunks must be a list")
        if payload.get("chunk_count") != len(descriptors):
            raise PreparedSubmissionStoreIntegrityError("Manifest chunk_count mismatch")
        ids = [item.get("chunk_id") for item in descriptors if isinstance(item, dict)]
        if len(ids) != len(descriptors) or len(ids) != len(set(ids)):
            raise PreparedSubmissionStoreIntegrityError("Invalid or duplicate chunk descriptors")
        total = 0
        for item in descriptors:
            required = {
                "chunk_id", "algorithm", "key_id", "nonce", "aad_version",
                "plaintext_size", "plaintext_sha256", "ciphertext_size",
                "ciphertext_sha256", "ciphertext_file",
            }
            if not required.issubset(item):
                raise PreparedSubmissionStoreIntegrityError("Incomplete chunk descriptor")
            expected_file = f"{self.CHUNKS_DIRECTORY}/{self._chunk_filename(item['chunk_id'])}"
            if item["ciphertext_file"] != expected_file:
                raise PreparedSubmissionStoreIntegrityError("Invalid ciphertext file path")
            total += item["ciphertext_size"]
        if payload.get("total_ciphertext_bytes") != total:
            raise PreparedSubmissionStoreIntegrityError("Manifest total size mismatch")
        return payload

    def load(
        self,
        object_id: str,
        version_id: str,
    ) -> tuple[EncryptedChunk, ...]:
        """Read and verify every ciphertext before reconstructing EncryptedChunk."""
        manifest = self._read_and_validate_manifest(object_id, version_id)
        base = self._final_path(object_id, version_id)
        result: list[EncryptedChunk] = []
        for item in manifest["chunks"]:
            try:
                ciphertext = (base / item["ciphertext_file"]).read_bytes()
                nonce = bytes.fromhex(item["nonce"])
                if len(ciphertext) != item["ciphertext_size"]:
                    raise PreparedSubmissionStoreIntegrityError(
                        f"Ciphertext size mismatch for {item['chunk_id']}"
                    )
                if hashlib.sha256(ciphertext).hexdigest() != item["ciphertext_sha256"]:
                    raise PreparedSubmissionStoreIntegrityError(
                        f"Ciphertext hash mismatch for {item['chunk_id']}"
                    )
                chunk = EncryptedChunk(
                    object_id=object_id,
                    chunk_id=item["chunk_id"],
                    algorithm=item["algorithm"],
                    key_id=item["key_id"],
                    nonce=nonce,
                    ciphertext=ciphertext,
                    plaintext_size=item["plaintext_size"],
                    plaintext_sha256=item["plaintext_sha256"],
                    aad_version=item["aad_version"],
                )
            except PreparedSubmissionStoreIntegrityError:
                raise
            except (FileNotFoundError, KeyError, TypeError, ValueError) as exc:
                raise PreparedSubmissionStoreIntegrityError(
                    f"Invalid persisted chunk: {item.get('chunk_id', '<unknown>')}"
                ) from exc
            result.append(chunk)

        return tuple(result)

    def read_manifest(self, object_id: str, version_id: str) -> dict[str, Any]:
        """Return a validated manifest without loading ciphertext bytes."""
        return self._read_and_validate_manifest(object_id, version_id)


    def scan_bundles(self) -> tuple[tuple[str, str], ...]:
        """Return identities of structurally valid published bundles.

        This is a metadata-only scan: ciphertext hashes are verified by
        ``load``. Invalid bundle directories are available separately through
        ``list_unreadable_bundle_directories``.
        """
        identities: list[tuple[str, str]] = []
        if not self._root.exists():
            return ()
        for object_path in self._root.iterdir():
            if not object_path.is_dir() or object_path.name == self._temporary_root.name:
                continue
            for version_path in object_path.iterdir():
                if not version_path.is_dir():
                    continue
                try:
                    raw = (version_path / self.MANIFEST_FILENAME).read_bytes()
                    payload = json.loads(raw.decode("utf-8"))
                    if not isinstance(payload, dict):
                        continue
                    object_id = payload.get("object_id")
                    version_id = payload.get("version_id")
                    if (
                        not isinstance(object_id, str)
                        or not object_id
                        or not isinstance(version_id, str)
                        or not version_id
                        or object_path.name != self._identifier(object_id, "object_id")
                        or version_path.name != self._identifier(version_id, "version_id")
                    ):
                        continue
                    self._read_and_validate_manifest(object_id, version_id)
                    self.load(object_id, version_id)
                    identities.append((object_id, version_id))
                except Exception:
                    continue
        return tuple(sorted(set(identities)))

    def list_unreadable_bundle_directories(self) -> tuple[str, ...]:
        """List published bundle directories whose manifest cannot be trusted."""
        unreadable: list[str] = []
        if not self._root.exists():
            return ()
        for object_path in self._root.iterdir():
            if not object_path.is_dir() or object_path.name == self._temporary_root.name:
                continue
            for version_path in object_path.iterdir():
                if not version_path.is_dir():
                    continue
                try:
                    raw = (version_path / self.MANIFEST_FILENAME).read_bytes()
                    payload = json.loads(raw.decode("utf-8"))
                    if not isinstance(payload, dict):
                        raise ValueError("manifest is not an object")
                    object_id = payload.get("object_id")
                    version_id = payload.get("version_id")
                    if (
                        not isinstance(object_id, str)
                        or not isinstance(version_id, str)
                        or object_path.name != self._identifier(object_id, "object_id")
                        or version_path.name != self._identifier(version_id, "version_id")
                    ):
                        raise ValueError("manifest identity does not match path")
                    self._read_and_validate_manifest(object_id, version_id)
                    self.load(object_id, version_id)
                except Exception:
                    unreadable.append(f"{object_path.name}/{version_path.name}")
        return tuple(sorted(unreadable))

    def list_temporary_directories(self) -> tuple[str, ...]:
        """List temporary write directories without deleting them."""
        if not self._temporary_root.exists():
            return ()
        return tuple(sorted(
            path.name for path in self._temporary_root.iterdir() if path.is_dir()
        ))

    def exists(self, object_id: str, version_id: str) -> bool:
        return self._final_path(object_id, version_id).is_dir()

