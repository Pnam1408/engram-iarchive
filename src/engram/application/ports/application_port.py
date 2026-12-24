"""Inbound port exposed by the Application to external Clients."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from .models import (
    EncryptedChunkSubmission,
    EncryptedChunkSubmissionReceipt,
    ObjectUpdateContext,
    VersionAdmissionReceipt,
    VersionCandidate,
)

from .object_pending_state import ObjectPendingState
from .recovery_context import ObjectRecoveryContext


@runtime_checkable
class ApplicationPort(Protocol):
    """Contract through which a Client interacts with the Application."""

    def get_object_update_context(
        self,
        object_id: str,
    ) -> ObjectUpdateContext:
        """Return the committed logical snapshot of an Object.

        Raises:
            ObjectNotFoundError: If the Object does not exist.
            ObjectUpdateContextConsistencyError:
                If Object Head and Object Chunk Index are inconsistent.
        """
        ...

    def get_object_pending_state(
        self,
        object_id: str,
    ) -> ObjectPendingState:
        """Return the authoritative committed/pending lifecycle snapshot."""
        ...

    def get_object_recovery_context(
        self,
        object_id: str,
    ) -> ObjectRecoveryContext:
        """Return committed state and verified metadata for active pending recovery."""
        ...

    def lookup_chunk_dedup(
        self,
        object_id: str,
        content_hash: bytes,
        plaintext_size: int,
    ) -> str | None:
        """Look up an existing ChunkID within the specified Object.

        Returns:
            Existing ChunkID if found, otherwise None.
        """
        ...

    def admit_version(
        self,
        candidate: VersionCandidate,
    ) -> VersionAdmissionReceipt:
        """Validate and admit a signed Version candidate."""
        ...

    def submit_encrypted_chunks(
        self,
        submission: EncryptedChunkSubmission,
    ) -> EncryptedChunkSubmissionReceipt:
        """Submit encrypted chunks for an already-admitted Version."""
        ...
