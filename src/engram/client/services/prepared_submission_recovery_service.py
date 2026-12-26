"""Read-only recovery scan for Client prepared submissions."""

from __future__ import annotations

from engram.client.contracts.prepared_submission_repository import (
    PreparedSubmissionRepository,
    PreparedSubmissionRepositoryIntegrityError,
)
from engram.client.infrastructure.prepared_submission import (
    LocalPreparedSubmissionStore,
)
from engram.client.models import (
    PreparedSubmissionRecoveryReport,
    PreparedSubmissionStatus,
)
from .prepared_submission_recovery_builder import PreparedSubmissionRecoveryBuilder


class PreparedSubmissionRecoveryError(Exception):
    """The persistent metadata inventory itself cannot be enumerated safely."""


class PreparedSubmissionRecoveryService:
    """Compare Client MetadataDB records with immutable filesystem bundles.

    This first recovery implementation is intentionally read-only. Run it
    during Client startup before accepting concurrent submission writes. It
    validates every known record and reports orphan/missing/corrupt artifacts,
    but does not infer network outcomes, change lifecycle checkpoints, or
    delete files.
    """

    def __init__(
        self,
        repository: PreparedSubmissionRepository,
        payload_store: LocalPreparedSubmissionStore,
        builder: PreparedSubmissionRecoveryBuilder | None = None,
    ) -> None:
        if repository is None:
            raise TypeError("repository is required")
        if not isinstance(payload_store, LocalPreparedSubmissionStore):
            raise TypeError("payload_store must be a LocalPreparedSubmissionStore")
        self.repository = repository
        self.payload_store = payload_store
        self.builder = builder or PreparedSubmissionRecoveryBuilder()

    def recover(self) -> PreparedSubmissionRecoveryReport:
        """Perform a deterministic, non-mutating recovery and integrity scan."""
        try:
            metadata_identities = self.repository.list_recovery_identities()
        except Exception as exc:
            raise PreparedSubmissionRecoveryError(
                f"Cannot enumerate prepared submission metadata: {exc}"
            ) from exc

        bundle_identities = self.payload_store.scan_bundles()
        metadata_set = set(metadata_identities)
        bundle_set = set(bundle_identities)
        missing_payload: set[tuple[str, str]] = set()
        unreadable_payload: set[tuple[str, str]] = set()
        for object_id, version_id in metadata_set - bundle_set:
            if self.payload_store.exists(object_id, version_id):
                unreadable_payload.add((object_id, version_id))
            else:
                missing_payload.add((object_id, version_id))

        verified_statuses: list[tuple[str, PreparedSubmissionStatus]] = []
        corrupted: list[str] = [version_id for _, version_id in unreadable_payload]
        for object_id, version_id in metadata_identities:
            if (object_id, version_id) not in bundle_set:
                continue
            try:
                record = self.repository.get(object_id, version_id)
            except PreparedSubmissionRepositoryIntegrityError:
                corrupted.append(version_id)
                continue
            if record is None:
                corrupted.append(version_id)
                continue
            verified_statuses.append((version_id, record.status))

        return self.builder.build(
            metadata_identities=metadata_identities,
            valid_bundle_identities=tuple(bundle_identities),
            missing_payload_identities=tuple(sorted(missing_payload)),
            corrupted_version_ids=tuple(corrupted),
            verified_statuses=tuple(verified_statuses),
            orphaned_temp_directories=self.payload_store.list_temporary_directories(),
            unreadable_bundle_directories=self.payload_store.list_unreadable_bundle_directories(),
        )