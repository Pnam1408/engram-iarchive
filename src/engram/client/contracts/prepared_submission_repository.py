"""Persistence contract for Client prepared submissions and checkpoints."""

from __future__ import annotations

from typing import Protocol, TYPE_CHECKING

from engram.client.models import (
    PreparedSubmissionRejectionStage,
    PreparedSubmissionStatus,
    StoredPreparedSubmission,
)

if TYPE_CHECKING:
    from engram.application.ports.models import (
        EncryptedChunkSubmissionReceipt,
    )
    from engram.client.models import PreparedClientSubmission


class PreparedSubmissionRepositoryIntegrityError(Exception):
    """Persisted prepared-submission metadata or payload fails integrity checks."""


class PreparedSubmissionRepositoryConflict(Exception):
    """Raised when immutable identity or lifecycle CAS preconditions conflict."""


class PreparedSubmissionRepository(Protocol):
    """Durable storage contract for exact prepared payloads and their status.

    Implementations persist encrypted chunk bytes in a durable filesystem store
    and lifecycle metadata in the Client MetadataDB. They must never regenerate
    ciphertext during reads or recovery.
    """

    def save_prepared(
        self,
        prepared: PreparedClientSubmission,
        *,
        created_at: int,
    ) -> StoredPreparedSubmission:
        """Durably insert PREPARED data, idempotently by immutable VersionID.

        An existing VersionID with the same canonical payload is idempotent;
        the same VersionID with different payload content raises
        PreparedSubmissionRepositoryConflict.
        """
        ...

    def get(
        self,
        object_id: str,
        version_id: str,
    ) -> StoredPreparedSubmission | None:
        """Return one stored submission scoped to its Object, if present."""
        ...

    def get_by_version_id(
        self,
        version_id: str,
    ) -> StoredPreparedSubmission | None:
        """Return one submission by globally unique VersionID, if present."""
        ...

    def transition(
        self,
        object_id: str,
        version_id: str,
        *,
        expected_status: PreparedSubmissionStatus,
        expected_revision: int,
        new_status: PreparedSubmissionStatus,
        updated_at: int,
        receipt: EncryptedChunkSubmissionReceipt | None = None,
        rejection_stage: PreparedSubmissionRejectionStage | None = None,
    ) -> StoredPreparedSubmission:
        """CAS a lifecycle checkpoint and return the updated record.

        Implementations must compare status and revision and write the update
        atomically under the shared per-Object Client persistence lock. Valid
        transitions are PREPARED -> ADMITTED/REJECTED,
        ADMITTED -> SUBMITTED/REJECTED, and SUBMITTED -> RECONCILED.
        SUBMITTED and RECONCILED require a matching receipt. REJECTED requires
        a rejection stage. RECONCILED and REJECTED are terminal.
        """
        ...

    def list_recovery_identities(self) -> tuple[tuple[str, str], ...]:
        """List ObjectID/VersionID pairs without reading filesystem payloads."""
        ...

    def list_resumable(
        self,
        object_id: str | None = None,
    ) -> tuple[StoredPreparedSubmission, ...]:
        """List PREPARED, ADMITTED and SUBMITTED records, optionally by Object."""
        ...
