from __future__ import annotations

from dataclasses import dataclass

from engram.application.models import PendingStorageStatus


@dataclass(frozen=True, slots=True)
class PendingVersionStorageEvaluation:
    """One Pending Version's physical-readiness evaluation."""

    object_id: str
    version_id: str
    sequence: int
    is_ready: bool
    previous_storage_status: PendingStorageStatus
    storage_status: PendingStorageStatus
    readiness_result: object

    def __post_init__(self) -> None:
        if not isinstance(self.object_id, str) or not self.object_id.strip():
            raise ValueError("object_id must be a non-empty string")
        if not isinstance(self.version_id, str) or not self.version_id.strip():
            raise ValueError("version_id must be a non-empty string")
        if isinstance(self.sequence, bool) or not isinstance(self.sequence, int) or self.sequence < 1:
            raise ValueError("sequence must be an integer >= 1")
        if type(self.is_ready) is not bool:
            raise TypeError("is_ready must be a bool")
        if not isinstance(self.previous_storage_status, PendingStorageStatus):
            raise TypeError("previous_storage_status must be PendingStorageStatus")
        if not isinstance(self.storage_status, PendingStorageStatus):
            raise TypeError("storage_status must be PendingStorageStatus")
        if getattr(self.readiness_result, "is_ready", None) is not self.is_ready:
            raise ValueError("readiness_result.is_ready does not match is_ready")

    @property
    def status_changed(self) -> bool:
        return self.previous_storage_status is not self.storage_status


@dataclass(frozen=True, slots=True)
class PendingVersionStorageResult:
    """Result of reconciling Pending Versions affected by one Generation or Object."""

    affected_object_ids: tuple[str, ...]
    evaluations: tuple[PendingVersionStorageEvaluation, ...]
    generation_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.affected_object_ids, tuple):
            raise TypeError("affected_object_ids must be a tuple")
        if any(
            not isinstance(object_id, str) or not object_id.strip()
            for object_id in self.affected_object_ids
        ):
            raise ValueError("affected_object_ids must contain non-empty strings")
        if len(set(self.affected_object_ids)) != len(self.affected_object_ids):
            raise ValueError("affected_object_ids must be unique")
        if not isinstance(self.evaluations, tuple):
            raise TypeError("evaluations must be a tuple")
        if any(not isinstance(item, PendingVersionStorageEvaluation) for item in self.evaluations):
            raise TypeError("evaluations contains an invalid item")
        if self.generation_id is not None and (
            not isinstance(self.generation_id, str) or not self.generation_id.strip()
        ):
            raise ValueError("generation_id must be a non-empty string or None")
        allowed = set(self.affected_object_ids)
        if any(item.object_id not in allowed for item in self.evaluations):
            raise ValueError("evaluation belongs to an unaffected Object")

    @property
    def ready_version_ids(self) -> tuple[str, ...]:
        return tuple(item.version_id for item in self.evaluations if item.is_ready)

    @property
    def blocked_version_ids(self) -> tuple[str, ...]:
        return tuple(item.version_id for item in self.evaluations if not item.is_ready)
