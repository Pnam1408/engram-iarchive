"""Summary of a prepared-submission filesystem recovery pass."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class PreparedSubmissionRecoveryReport:
    recovered_version_ids: tuple[str, ...] = ()
    corrupted_version_ids: tuple[str, ...] = ()
    orphaned_temp_directories: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for field_name in (
            "recovered_version_ids",
            "corrupted_version_ids",
            "orphaned_temp_directories",
        ):
            values = getattr(self, field_name)
            if not isinstance(values, tuple):
                raise TypeError(f"{field_name} must be a tuple")
            if any(not isinstance(value, str) or not value for value in values):
                raise ValueError(f"{field_name} must contain non-empty strings")
            if len(values) != len(set(values)):
                raise ValueError(f"{field_name} must not contain duplicates")
