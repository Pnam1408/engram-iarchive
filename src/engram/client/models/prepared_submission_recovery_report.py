"""Read-only outcome of a prepared-submission recovery scan."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class PreparedSubmissionRecoveryReport:
    """Inventory and integrity findings from one recovery pass.

    ``recovered_version_ids`` is retained for compatibility but remains empty
    in the current design: filesystem manifests do not contain the signed
    Version/Delta metadata required to recreate a complete submission.
    Recovery is deliberately observational and never deletes or transitions
    persisted submissions.
    """

    recovered_version_ids: tuple[str, ...] = ()
    corrupted_version_ids: tuple[str, ...] = ()
    orphaned_temp_directories: tuple[str, ...] = ()
    verified_version_ids: tuple[str, ...] = ()
    missing_payload_version_ids: tuple[str, ...] = ()
    orphaned_bundle_ids: tuple[str, ...] = ()
    unreadable_bundle_directories: tuple[str, ...] = ()
    resumable_version_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for field_name in (
            "recovered_version_ids",
            "corrupted_version_ids",
            "orphaned_temp_directories",
            "verified_version_ids",
            "missing_payload_version_ids",
            "orphaned_bundle_ids",
            "unreadable_bundle_directories",
            "resumable_version_ids",
        ):
            values = getattr(self, field_name)
            if not isinstance(values, tuple):
                raise TypeError(f"{field_name} must be a tuple")
            if any(not isinstance(value, str) or not value for value in values):
                raise ValueError(f"{field_name} must contain non-empty strings")
            if len(values) != len(set(values)):
                raise ValueError(f"{field_name} must not contain duplicates")
