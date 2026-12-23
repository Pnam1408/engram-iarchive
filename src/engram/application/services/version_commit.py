from __future__ import annotations

from engram.application.coordination import ObjectLockManager
from typing import Protocol

from engram.application.models import (
    PendingVersion,
    PendingStorageStatus,
    PendingCommitStatus,
    CiphertextStatus,
)
from engram.metadata.pending.repositories import (
    PendingVersionRepository,
    ObjectPendingHeadRepository,
)

from engram.metadata.database import MetadataDB
from engram.metadata.logical.models import Object, Version, VersionDelta
from engram.metadata.logical.repositories import (
    ObjectRepository,
    VersionRepository,
    VersionDeltaRepository,
    ObjectChunkIndexRepository,
    ChunkRepository,
    ObjectChunkIndexError,
)
from engram.commitment.version import VersionCommitmentService
from engram.metadata.logical.services.version_builder import VersionBuildResult
from engram.metadata.logical.services.version_signer import verify_ed25519_signature
from engram.metadata.logical.services.object_chunk_index_updater import (
    ObjectChunkIndexUpdater,
    ObjectChunkIndexUpdateError,
)


class VersionCommitError(Exception):
    """Base error raised while committing a signed Logical Version."""


class ObjectNotFoundError(VersionCommitError):
    """The target Object does not exist."""


class VersionHeadConflictError(VersionCommitError):
    """The Object Head changed since the Version was built."""


class InvalidVersionBuildResultError(VersionCommitError):
    """The VersionBuildResult is internally inconsistent or invalid."""


class PhysicalReadinessError(VersionCommitError):
    """The physical data required by this Version is not ready.

    ``readiness_result`` contains the detailed per-ChunkRef evaluation when the
    injected checker supports ``evaluate_build_result``. It is intentionally
    diagnostic only; the commit coordinator never persists it as authority.
    """

    def __init__(self, message: str, *, readiness_result=None) -> None:
        super().__init__(message)
        self.readiness_result = readiness_result


class MetadataCommitError(VersionCommitError):
    """The atomic metadata batch could not be committed."""


class PendingVersionCommitError(VersionCommitError):
    """The Pending Version is missing, ineligible, or inconsistent."""


class PhysicalReadinessChecker(Protocol):
    """Minimal synchronous readiness contract supplied by the Application layer."""

    def is_ready(self, result: VersionBuildResult) -> bool:
        """Return True only when all physical data required by result is durable."""
        ...


class PhysicalReadinessEvaluator(Protocol):
    """Detailed evaluator implemented by VersionPhysicalReadinessService."""

    def evaluate_build_result(self, result: VersionBuildResult):
        """Return a result exposing an exact boolean ``is_ready`` attribute."""
        ...


class VersionCommitCoordinator:
    """
    Atomically publishes Version, VersionDelta, Object Chunk Index, MMR metadata, and Object Head.

    Concurrency is serialized per Object within this process. This is not a
    cross-process transaction/lock; deployments with multiple writers must add
    an external per-Object coordinator or transactional storage.
    """

    def __init__(
        self,
        db: MetadataDB,
        physical_readiness: PhysicalReadinessChecker,
        *,
        lock_manager: ObjectLockManager,
        commitment_service: VersionCommitmentService | None = None,
        object_repository: ObjectRepository | None = None,
        version_repository: VersionRepository | None = None,
        delta_repository: VersionDeltaRepository | None = None,
        index_updater: ObjectChunkIndexUpdater | None = None,
        mmr_metadata_service=None,
        pending_version_repository: PendingVersionRepository | None = None,
        pending_head_repository: ObjectPendingHeadRepository | None = None,
    ) -> None:
        if db is None:
            raise TypeError("db is required")
        if not (
            callable(getattr(physical_readiness, "evaluate_build_result", None))
            or callable(getattr(physical_readiness, "is_ready", None))
        ):
            raise TypeError(
                "physical_readiness must provide evaluate_build_result(result) "
                "or is_ready(result)"
            )
        self._db = db
        self._objects = object_repository or ObjectRepository(db)
        self._versions = version_repository or VersionRepository(db)
        self._deltas = delta_repository or VersionDeltaRepository(db)
        self._readiness = physical_readiness
        self._commitments = commitment_service or VersionCommitmentService()
        from engram.metadata.mmr.services import MMRMetadataService

        self._mmr_metadata = mmr_metadata_service or MMRMetadataService(
            db,
            commitment_service=self._commitments,
            object_repository=self._objects,
            version_repository=self._versions,
        )
        self._index_updater = index_updater or ObjectChunkIndexUpdater(
            ObjectChunkIndexRepository(db),
            ChunkRepository(db),
        )

        self._lock_manager = lock_manager
        self._pending_versions = pending_version_repository or PendingVersionRepository(db)
        self._pending_heads = pending_head_repository or ObjectPendingHeadRepository(db)

    def commit(
        self,
        result: VersionBuildResult,
        *,
        expected_head_sequence: int,
    ) -> Version:
        """Commit a standalone VersionBuildResult.

        Pending Version callers should use ``commit_pending`` so the logical
        records and Pending lifecycle transition share one MetadataBatch.
        """
        self._validate_commit_arguments(result, expected_head_sequence)
        with self._lock_manager.lock_for(result.version.object_id):
            return self._commit_locked(
                result,
                expected_head_sequence=expected_head_sequence,
                pending_sequence=None,
            )

    def commit_pending(
        self,
        object_id: str,
        sequence: int,
        *,
        expected_head_sequence: int,
    ) -> Version:
        """Atomically publish the next Pending Version and mark it COMMITTED.

        The Pending Version record is retained as lifecycle/history metadata.
        ObjectPendingHead is deleted only when the committed candidate was the
        highest admitted Pending Version; otherwise the pointer continues to
        reference the later candidate in the pending chain.
        """
        if not isinstance(object_id, str) or not object_id.strip():
            raise ValueError("object_id must be a non-empty string")
        if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 1:
            raise ValueError("sequence must be an integer >= 1")
        if (
            isinstance(expected_head_sequence, bool)
            or not isinstance(expected_head_sequence, int)
            or expected_head_sequence < 0
        ):
            raise ValueError("expected_head_sequence must be a non-negative integer")

        with self._lock_manager.lock_for(object_id):
            pending = self._pending_versions.get(object_id, sequence)
            if pending is None:
                raise PendingVersionCommitError(
                    f"PendingVersion {object_id!r}/{sequence} does not exist"
                )
            if pending.version.object_id != object_id or pending.version.sequence != sequence:
                raise PendingVersionCommitError(
                    "PendingVersion identity does not match its storage key"
                )
            if pending.commit_status is not PendingCommitStatus.PENDING:
                raise PendingVersionCommitError(
                    f"PendingVersion cannot be committed from status "
                    f"{pending.commit_status.value!r}"
                )
            if pending.ciphertext_status is not CiphertextStatus.VERIFIED:
                raise PendingVersionCommitError(
                    "PendingVersion ciphertext must be VERIFIED before commit"
                )
            if pending.storage_status is not PendingStorageStatus.READY:
                raise PendingVersionCommitError(
                    "PendingVersion storage status must be READY before commit"
                )

            self._validate_pending_head(object_id, pending)
            result = VersionBuildResult(version=pending.version, delta=pending.delta)
            self._validate_commit_arguments(result, expected_head_sequence)
            return self._commit_locked(
                result,
                expected_head_sequence=expected_head_sequence,
                pending_sequence=sequence,
            )

    def _validate_pending_head(self, object_id: str, pending: PendingVersion) -> None:
        head = self._pending_heads.get(object_id)
        if head is None:
            raise PendingVersionCommitError(
                "ObjectPendingHead is missing while a Pending Version exists"
            )
        if head.object_id != object_id or head.sequence < pending.version.sequence:
            raise PendingVersionCommitError(
                "ObjectPendingHead is inconsistent with the Pending Version"
            )
        if head.sequence == pending.version.sequence:
            if head.pending_version_id != pending.version.version_id:
                raise PendingVersionCommitError(
                    "ObjectPendingHead does not identify the Pending Version being committed"
                )
            return

        tail = self._pending_versions.get_by_version_id(
            object_id,
            head.pending_version_id,
        )
        if (
            tail is None
            or tail.version.sequence != head.sequence
            or tail.commit_status is not PendingCommitStatus.PENDING
        ):
            raise PendingVersionCommitError(
                "ObjectPendingHead does not reference a valid Pending Version"
            )

    @staticmethod
    def _validate_commit_arguments(
        result: VersionBuildResult,
        expected_head_sequence: int,
    ) -> None:
        if not isinstance(result, VersionBuildResult):
            raise TypeError("result must be a VersionBuildResult")
        if (
            isinstance(expected_head_sequence, bool)
            or not isinstance(expected_head_sequence, int)
            or expected_head_sequence < 0
        ):
            raise ValueError("expected_head_sequence must be a non-negative integer")
        if not isinstance(result.version, Version):
            raise InvalidVersionBuildResultError("result.version must be a Version")
        if not isinstance(result.delta, VersionDelta):
            raise InvalidVersionBuildResultError("result.delta must be a VersionDelta")

    def _commit_locked(
        self,
        result: VersionBuildResult,
        *,
        expected_head_sequence: int,
        pending_sequence: int | None,
    ) -> Version:
        version = result.version
        delta = result.delta
        obj = self._objects.get(version.object_id)
        if obj is None:
            raise ObjectNotFoundError(
                f"Object {version.object_id!r} does not exist"
            )
        if obj.head_sequence != expected_head_sequence:
            raise VersionHeadConflictError(
                f"Expected Head sequence {expected_head_sequence}, "
                f"found {obj.head_sequence}"
            )

        self._validate_result(obj, result)
        readiness_result = None
        try:
            evaluator = getattr(self._readiness, "evaluate_build_result", None)
            if callable(evaluator):
                readiness_result = evaluator(result)
                ready = getattr(readiness_result, "is_ready", None)
            else:
                ready = self._readiness.is_ready(result)
        except Exception as exc:
            raise PhysicalReadinessError(
                "Physical readiness evaluation failed"
            ) from exc

        if ready is not True:
            details = self._format_readiness_failure(readiness_result)
            raise PhysicalReadinessError(
                "Physical data required by this Version is not ready" + details,
                readiness_result=readiness_result,
            )

        updated_object = Object(
            object_id=obj.object_id,
            head_sequence=version.sequence,
            head_version_id=version.version_id,
            created_at=obj.created_at,
            updated_at=version.created_at,
        )

        try:
            with self._db.batch() as batch:
                self._versions.put(version, batch)
                self._deltas.put(delta, batch)
                self._index_updater.stage_delta(
                    object_id=obj.object_id,
                    delta=delta,
                    expected_sequence=obj.head_sequence,
                    batch=batch,
                )
                manifest_hash = self._commitments.compute_manifest_hash(version)
                self._mmr_metadata.stage_append(
                    object_id=obj.object_id,
                    sequence=version.sequence,
                    version_manifest_hash=manifest_hash,
                    expected_leaf_count=obj.head_sequence,
                    batch=batch,
                )
                self._objects.put(updated_object, batch)

                if pending_sequence is not None:
                    self._pending_versions.update_status(
                        obj.object_id,
                        pending_sequence,
                        commit_status=PendingCommitStatus.COMMITTED,
                        batch=batch,
                    )
                    pending_head = self._pending_heads.get(obj.object_id)
                    if pending_head is None:
                        raise PendingVersionCommitError(
                            "ObjectPendingHead disappeared during Pending commit"
                        )
                    if pending_head.sequence == pending_sequence:
                        self._pending_heads.delete(
                            obj.object_id,
                            expected_head=pending_head,
                            batch=batch,
                        )

                batch.commit()
        except (ObjectChunkIndexUpdateError, ObjectChunkIndexError):
            raise
        except PendingVersionCommitError:
            raise
        except Exception as exc:
            raise MetadataCommitError(
                "Failed to atomically commit Version, Delta, Object Chunk Index, "
                "MMR metadata, Object Head, and Pending Version lifecycle"
                if pending_sequence is not None
                else "Failed to atomically commit Version, Delta, Object Chunk Index, MMR metadata, and Object Head"
            ) from exc

        return version

    @staticmethod
    def _format_readiness_failure(readiness_result) -> str:
        """Build a concise diagnostic without making it part of commit logic."""
        if readiness_result is None:
            return ""
        unavailable = getattr(readiness_result, "chunk_refs", None)
        if unavailable is None:
            return ""
        blocked = [item for item in unavailable if getattr(item, "available", None) is False]
        if not blocked:
            return ""
        descriptions = []
        for item in blocked[:8]:
            chunk_ref_id = getattr(item, "chunk_ref_id", "unknown")
            reason = getattr(item, "reason", None) or "unavailable"
            descriptions.append(f"{chunk_ref_id} ({reason})")
        suffix = "" if len(blocked) <= 8 else f", and {len(blocked) - 8} more"
        return "; unavailable ChunkRefs: " + ", ".join(descriptions) + suffix

    def _validate_result(
        self,
        obj: Object,
        result: VersionBuildResult,
    ) -> None:
        version = result.version
        delta = result.delta

        if delta.object_id != obj.object_id:
            raise InvalidVersionBuildResultError(
                "Delta object_id does not match Object"
            )
        if version.object_id != obj.object_id:
            raise InvalidVersionBuildResultError(
                "Version object_id does not match Object"
            )
        expected_sequence = obj.head_sequence + 1
        if version.sequence != expected_sequence or delta.sequence != expected_sequence:
            raise InvalidVersionBuildResultError(
                f"Version and Delta sequence must both be {expected_sequence}"
            )
        if delta.version_id != version.version_id:
            raise InvalidVersionBuildResultError(
                "VersionID does not match between Version and Delta"
            )
        if version.created_at != delta.created_at:
            raise InvalidVersionBuildResultError(
                "Version and Delta timestamps must match"
            )
        if version.created_at < obj.updated_at:
            raise InvalidVersionBuildResultError(
                "Version timestamp must not be earlier than Object.updated_at"
            )

        expected_delta_root = self._commitments.compute_delta_root(delta)
        if version.delta_root != expected_delta_root:
            raise InvalidVersionBuildResultError(
                "Version delta_root does not match the supplied Delta"
            )

        if obj.head_sequence == 0:
            if version.parent_version_id is not None:
                raise InvalidVersionBuildResultError(
                    "First Version must not have a parent"
                )
            if version.previous_version_hash is not None:
                raise InvalidVersionBuildResultError(
                    "First Version must not have a previous Version hash"
                )
        else:
            parent = self._versions.get(obj.object_id, obj.head_sequence)
            if parent is None or parent.version_id != obj.head_version_id:
                raise InvalidVersionBuildResultError(
                    "Stored Object Head does not reference a valid parent Version"
                )
            if version.parent_version_id != parent.version_id:
                raise InvalidVersionBuildResultError(
                    "Version parent does not match current Object Head"
                )
            expected_parent_hash = self._commitments.compute_manifest_hash(parent)
            if version.previous_version_hash != expected_parent_hash:
                raise InvalidVersionBuildResultError(
                    "Version previous_version_hash does not match parent Version"
                )

        manifest_hash = self._commitments.compute_manifest_hash(version)
        if not verify_ed25519_signature(
            version.writer_public_key,
            manifest_hash,
            version.signature,
        ):
            raise InvalidVersionBuildResultError("Version Ed25519 signature is invalid")
