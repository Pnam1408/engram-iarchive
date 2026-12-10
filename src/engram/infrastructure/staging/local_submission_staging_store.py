from __future__ import annotations

import hashlib
import os
import shutil
import uuid
from pathlib import Path


class LocalSubmissionStagingStore:
    """
    Filesystem-backed storage for independently staged submissions.

    Directory layout:

        root/
            .tmp/
                <temporary-id>/
                    records/
                    manifest.json
            <object-key>/
                <version-key>/
                    records/
                    manifest.json

    A finalized submission is immutable.
    """

    MANIFEST_FILENAME = "manifest.json"
    RECORDS_DIRECTORY = "records"

    def __init__(self, root: str | Path) -> None:
        self._root = Path(root)
        self._temporary_root = self._root / ".tmp"

        self._root.mkdir(parents=True, exist_ok=True)
        self._temporary_root.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # Path helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _hash_identifier(value: str) -> str:
        if not isinstance(value, str) or not value:
            raise ValueError("Identifier must be a non-empty string")

        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    def _submission_path(
        self,
        object_id: str,
        version_id: str,
    ) -> Path:
        object_key = self._hash_identifier(object_id)
        version_key = self._hash_identifier(version_id)

        return self._root / object_key / version_key

    def _temporary_path(self, temporary_id: str) -> Path:
        try:
            normalized_id = str(uuid.UUID(temporary_id))
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError("Invalid temporary_id") from exc

        return self._temporary_root / normalized_id

    @staticmethod
    def _record_filename(chunk_id: str) -> str:
        if not isinstance(chunk_id, str) or not chunk_id:
            raise ValueError("chunk_id must be a non-empty string")

        record_key = hashlib.sha256(chunk_id.encode("utf-8")).hexdigest()

        return f"{record_key}.record"

    # ------------------------------------------------------------------
    # Durability helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _fsync_file(path: Path) -> None:
        with path.open("rb") as file:
            os.fsync(file.fileno())

    @staticmethod
    def _fsync_directory(path: Path) -> None:
        """
        Sync directory metadata on POSIX.

        Windows does not support opening directories through this
        mechanism, so directory fsync is skipped there.
        """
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

        with path.open("xb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())

    # ------------------------------------------------------------------
    # Temporary staging
    # ------------------------------------------------------------------

    def create_temporary(
        self,
        object_id: str,
        version_id: str,
    ) -> str:
        # Validate identifiers before creating any directory.
        self._hash_identifier(object_id)
        self._hash_identifier(version_id)

        temporary_id = str(uuid.uuid4())
        temporary_path = self._temporary_path(temporary_id)

        temporary_path.mkdir(parents=False, exist_ok=False)
        (temporary_path / self.RECORDS_DIRECTORY).mkdir()

        self._fsync_directory(temporary_path)
        self._fsync_directory(self._temporary_root)

        return temporary_id

    def write_record(
        self,
        temporary_id: str,
        chunk_id: str,
        data: bytes,
    ) -> str:
        temporary_path = self._temporary_path(temporary_id)

        if not temporary_path.is_dir():
            raise FileNotFoundError(
                f"Temporary staging area does not exist: {temporary_id}"
            )

        filename = self._record_filename(chunk_id)
        record_path = temporary_path / self.RECORDS_DIRECTORY / filename

        self._write_new_file(record_path, data)
        self._fsync_directory(record_path.parent)

        return f"{self.RECORDS_DIRECTORY}/{filename}"

    def write_manifest(
        self,
        temporary_id: str,
        manifest: bytes,
    ) -> None:
        temporary_path = self._temporary_path(temporary_id)

        if not temporary_path.is_dir():
            raise FileNotFoundError(
                f"Temporary staging area does not exist: {temporary_id}"
            )

        manifest_path = temporary_path / self.MANIFEST_FILENAME

        self._write_new_file(manifest_path, manifest)
        self._fsync_directory(temporary_path)

    # ------------------------------------------------------------------
    # Finalization
    # ------------------------------------------------------------------

    def finalize(
        self,
        temporary_id: str,
        object_id: str,
        version_id: str,
    ) -> None:
        temporary_path = self._temporary_path(temporary_id)
        final_path = self._submission_path(object_id, version_id)

        if not temporary_path.is_dir():
            raise FileNotFoundError(
                f"Temporary staging area does not exist: {temporary_id}"
            )

        if not (temporary_path / self.MANIFEST_FILENAME).is_file():
            raise FileNotFoundError("Staging manifest has not been written")

        records_path = temporary_path / self.RECORDS_DIRECTORY
        if not records_path.is_dir():
            raise FileNotFoundError("Staging records directory is missing")

        final_path.parent.mkdir(parents=True, exist_ok=True)

        if final_path.exists():
            raise FileExistsError(
                "A finalized submission already exists for "
                f"object_id={object_id}, version_id={version_id}"
            )

        # Both paths are under the same root filesystem.
        # Directory rename publishes the entire staging area atomically.
        os.rename(temporary_path, final_path)

        self._fsync_directory(final_path.parent)
        self._fsync_directory(self._temporary_root)

    # ------------------------------------------------------------------
    # Reading finalized submissions
    # ------------------------------------------------------------------

    def read_record(
        self,
        object_id: str,
        version_id: str,
        chunk_id: str,
    ) -> bytes:
        submission_path = self._submission_path(object_id, version_id)

        if not submission_path.is_dir():
            raise FileNotFoundError("Finalized submission does not exist")

        filename = self._record_filename(chunk_id)
        record_path = submission_path / self.RECORDS_DIRECTORY / filename

        return record_path.read_bytes()

    def read_manifest(
        self,
        object_id: str,
        version_id: str,
    ) -> bytes:
        submission_path = self._submission_path(object_id, version_id)

        if not submission_path.is_dir():
            raise FileNotFoundError("Finalized submission does not exist")

        manifest_path = submission_path / self.MANIFEST_FILENAME
        return manifest_path.read_bytes()

    def exists(
        self,
        object_id: str,
        version_id: str,
    ) -> bool:
        submission_path = self._submission_path(object_id, version_id)

        return (
            submission_path.is_dir()
            and (submission_path / self.MANIFEST_FILENAME).is_file()
            and (submission_path / self.RECORDS_DIRECTORY).is_dir()
        )

    # ------------------------------------------------------------------
    # Cleanup
    # ------------------------------------------------------------------

    def discard_temporary(
        self,
        temporary_id: str,
    ) -> None:
        temporary_path = self._temporary_path(temporary_id)

        if not temporary_path.exists():
            return

        if not temporary_path.is_dir():
            raise ValueError("Temporary staging path is not a directory")

        shutil.rmtree(temporary_path)
        self._fsync_directory(self._temporary_root)
