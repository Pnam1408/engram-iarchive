"""Pure aggregation logic for prepared-submission recovery findings."""

from __future__ import annotations

from engram.client.models import (
    PreparedSubmissionRecoveryReport,
    PreparedSubmissionStatus,
)


class PreparedSubmissionRecoveryPlanError(Exception):
    """Recovery inventory inputs are inconsistent."""


class PreparedSubmissionRecoveryBuilder:
    """Build a deterministic report without accessing persistence or filesystems."""

    def build(
        self,
        *,
        metadata_identities: tuple[tuple[str, str], ...],
        valid_bundle_identities: tuple[tuple[str, str], ...],
        missing_payload_identities: tuple[tuple[str, str], ...],
        corrupted_version_ids: tuple[str, ...],
        verified_statuses: tuple[tuple[str, PreparedSubmissionStatus], ...],
        orphaned_temp_directories: tuple[str, ...],
        unreadable_bundle_directories: tuple[str, ...],
    ) -> PreparedSubmissionRecoveryReport:
        metadata = set(metadata_identities)
        bundles = set(valid_bundle_identities)
        missing = set(missing_payload_identities)
        if not missing.issubset(metadata):
            raise PreparedSubmissionRecoveryPlanError(
                "Missing-payload identities must exist in metadata inventory"
            )
        verified_ids = {version_id for version_id, _ in verified_statuses}
        if len(verified_ids) != len(verified_statuses):
            raise PreparedSubmissionRecoveryPlanError(
                "Verified VersionIDs must be unique"
            )
        resumable = {
            version_id
            for version_id, status in verified_statuses
            if status in {
                PreparedSubmissionStatus.PREPARED,
                PreparedSubmissionStatus.ADMITTED,
                PreparedSubmissionStatus.SUBMITTED,
            }
        }
        return PreparedSubmissionRecoveryReport(
            recovered_version_ids=(),
            corrupted_version_ids=tuple(sorted(set(corrupted_version_ids))),
            orphaned_temp_directories=tuple(sorted(set(orphaned_temp_directories))),
            verified_version_ids=tuple(sorted(verified_ids)),
            missing_payload_version_ids=tuple(sorted(v for _, v in missing)),
            orphaned_bundle_ids=tuple(
                sorted(f"{object_id}/{version_id}" for object_id, version_id in bundles - metadata)
            ),
            unreadable_bundle_directories=tuple(sorted(set(unreadable_bundle_directories))),
            resumable_version_ids=tuple(sorted(resumable)),
        )
