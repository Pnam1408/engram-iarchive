from __future__ import annotations

from typing import Protocol


class SubmissionStagingStore(Protocol):
    def create_temporary(
        self,
        object_id: str,
        version_id: str,
    ) -> str:
        """
        Create a temporary staging area.

        Returns an opaque temporary identifier.
        """
        ...

    def write_record(
        self,
        temporary_id: str,
        chunk_id: str,
        data: bytes,
    ) -> str:
        """
        Write one encoded encrypted-chunk record.

        Returns its relative path inside the staging area.
        """
        ...

    def write_manifest(
        self,
        temporary_id: str,
        manifest: bytes,
    ) -> None:
        """
        Write the staging manifest into the temporary area.
        """
        ...

    def finalize(
        self,
        temporary_id: str,
        object_id: str,
        version_id: str,
    ) -> None:
        """
        Durably publish the temporary staging area.

        Must not overwrite an existing finalized submission.
        """
        ...

    def read_record(
        self,
        object_id: str,
        version_id: str,
        chunk_id: str,
    ) -> bytes: ...

    def read_manifest(
        self,
        object_id: str,
        version_id: str,
    ) -> bytes: ...

    def exists(
        self,
        object_id: str,
        version_id: str,
    ) -> bool: ...

    def discard_temporary(
        self,
        temporary_id: str,
    ) -> None:
        """
        Remove an unpublished temporary staging area.
        """
        ...
