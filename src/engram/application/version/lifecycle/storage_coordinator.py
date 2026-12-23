from __future__ import annotations

from engram.application.models import (
    CiphertextStatus,
    PendingCommitStatus,
    PendingStorageStatus,
)
from engram.metadata.database import MetadataDB
from .models import (
    PendingVersionStorageEvaluation,
    PendingVersionStorageResult,
)
from .ports import (
    GenerationManifestEntryReader,
    ObjectLockProvider,
    ObjectReader,
    PendingPhysicalReadinessEvaluator,
    PendingVersionRepositoryPort,
)


class PendingVersionStorageError(Exception):
    """Base error raised while reconciling Pending Version storage readiness."""


class PendingVersionStorageIntegrityError(PendingVersionStorageError):
    """Persisted logical/physical metadata is inconsistent."""


class PendingVersionStorageObjectNotFoundError(PendingVersionStorageError):
    """The Object being reconciled does not exist."""


class PendingVersionStorageCoordinator:
    """Reconcile physical readiness for Pending Versions affected by storage work.

    This service does not run the Generation workflow and does not commit logical
    Versions. It discovers affected Objects from immutable Generation Manifest
    entries, evaluates each complete Pending Version ChunkRef set, and updates
    only the Pending Version storage lifecycle.
    """

    def __init__(
        self,
        db: MetadataDB,
        *,
        manifest_entries: GenerationManifestEntryReader,
        pending_versions: PendingVersionRepositoryPort,
        objects: ObjectReader,
        physical_readiness: PendingPhysicalReadinessEvaluator,
        lock_manager: ObjectLockProvider,
    ) -> None:
        dependencies = (
            ("db", db),
            ("manifest_entries", manifest_entries),
            ("pending_versions", pending_versions),
            ("objects", objects),
            ("physical_readiness", physical_readiness),
            ("lock_manager", lock_manager),
        )
        for name, dependency in dependencies:
            if dependency is None:
                raise TypeError(f"{name} is required")

        required = (
            (manifest_entries, "list_for_generation"),
            (pending_versions, "list_for_object"),
            (pending_versions, "update_status"),
            (objects, "get"),
            (physical_readiness, "evaluate_pending"),
            (lock_manager, "lock_for"),
        )
        for dependency, method in required:
            if not callable(getattr(dependency, method, None)):
                raise TypeError(f"{type(dependency).__name__} must provide {method}()")

        self._db = db
        self._manifest_entries = manifest_entries
        self._pending_versions = pending_versions
        self._objects = objects
        self._readiness = physical_readiness
        self._locks = lock_manager

    def on_generation_processed(
        self,
        generation_id: str,
    ) -> PendingVersionStorageResult:
        """Reconcile every Object represented in a persisted Generation Manifest.

        The Generation may contain chunks from several Objects. Object IDs are
        deduplicated before reconciliation; no Version-to-Generation ownership
        mapping is created.
        """
        self._require_non_empty_string(generation_id, "generation_id")
        entries = self._manifest_entries.list_for_generation(generation_id)

        object_ids: set[str] = set()
        for entry in entries:
            if getattr(entry, "generation_id", None) != generation_id:
                raise PendingVersionStorageIntegrityError(
                    "Manifest entry belongs to a different Generation"
                )
            object_id = getattr(entry, "object_id", None)
            if not isinstance(object_id, str) or not object_id.strip():
                raise PendingVersionStorageIntegrityError(
                    "Generation Manifest contains an invalid object_id"
                )
            object_ids.add(object_id)

        ordered_object_ids = tuple(sorted(object_ids))
        evaluations = []
        for object_id in ordered_object_ids:
            result = self.reconcile_object(object_id)
            evaluations.extend(result.evaluations)

        return PendingVersionStorageResult(
            generation_id=generation_id,
            affected_object_ids=ordered_object_ids,
            evaluations=tuple(evaluations),
        )

    def reconcile_object(
        self,
        object_id: str,
    ) -> PendingVersionStorageResult:
        """Re-evaluate all eligible Pending Versions for one Object."""
        self._require_non_empty_string(object_id, "object_id")

        with self._locks.lock_for(object_id):
            obj = self._objects.get(object_id)
            if obj is None:
                raise PendingVersionStorageObjectNotFoundError(
                    f"Object {object_id!r} does not exist"
                )

            start_sequence = obj.head_sequence + 1
            pending_versions = self._pending_versions.list_for_object(
                object_id,
                start_sequence=start_sequence,
            )

            evaluations = []
            for pending in pending_versions:
                version = pending.version
                if version.object_id != object_id:
                    raise PendingVersionStorageIntegrityError(
                        "PendingVersion belongs to a different Object"
                    )
                if version.sequence < start_sequence:
                    raise PendingVersionStorageIntegrityError(
                        "PendingVersion sequence precedes the committed Object Head"
                    )
                if pending.commit_status is not PendingCommitStatus.PENDING:
                    continue
                if pending.ciphertext_status is not CiphertextStatus.VERIFIED:
                    continue
                if pending.storage_status is PendingStorageStatus.UNRECOVERABLE:
                    continue

                readiness = self._readiness.evaluate_pending(
                    object_id,
                    version.sequence,
                )
                ready = getattr(readiness, "is_ready", None)
                if type(ready) is not bool:
                    raise PendingVersionStorageIntegrityError(
                        "Physical readiness result must expose a boolean is_ready"
                    )

                previous_status = pending.storage_status
                target_status = previous_status
                if ready:
                    if previous_status in {
                        PendingStorageStatus.NOT_STARTED,
                        PendingStorageStatus.IN_PROGRESS,
                    }:
                        target_status = PendingStorageStatus.READY
                elif previous_status is PendingStorageStatus.NOT_STARTED:
                    # The candidate has verified ciphertext but is still waiting
                    # for one or more required physical sources to become usable.
                    target_status = PendingStorageStatus.IN_PROGRESS

                if target_status is not previous_status:
                    self._persist_storage_status(
                        object_id,
                        version.sequence,
                        target_status,
                    )

                evaluations.append(
                    PendingVersionStorageEvaluation(
                        object_id=object_id,
                        version_id=version.version_id,
                        sequence=version.sequence,
                        is_ready=ready,
                        previous_storage_status=previous_status,
                        storage_status=target_status,
                        readiness_result=readiness,
                    )
                )

            return PendingVersionStorageResult(
                affected_object_ids=(object_id,),
                evaluations=tuple(evaluations),
            )

    def _persist_storage_status(
        self,
        object_id: str,
        sequence: int,
        status: PendingStorageStatus,
    ) -> None:
        try:
            with self._db.batch() as batch:
                self._pending_versions.update_status(
                    object_id,
                    sequence,
                    storage_status=status,
                    batch=batch,
                )
                batch.commit()
        except Exception as exc:
            raise PendingVersionStorageError(
                f"Failed to persist PendingVersion storage status for "
                f"{object_id!r}/{sequence}"
            ) from exc

    @staticmethod
    def _require_non_empty_string(value: str, field: str) -> None:
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{field} must be a non-empty string")
