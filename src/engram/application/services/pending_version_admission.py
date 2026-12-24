from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from time import time_ns
from typing import Callable

from engram.application.coordination.object_lock_manager import (
    ObjectLockManager,
)
from engram.application.models import (
    PendingVersion,
    ObjectPendingHead,
    StorageSubmission,
    PendingCommitStatus,
)
from engram.metadata.pending.repositories import (
    PendingVersionRepository,
    ObjectPendingHeadRepository,
)
from engram.application.verification import (
    VersionSignatureVerifier,
    StorageSubmissionVerifier,
)
from engram.commitment.version.service import VersionCommitmentService
from engram.metadata.database import MetadataDB
from engram.metadata.logical.models import (
    Object,
    Version,
    VersionDelta,
    version,
)
from engram.metadata.logical.repositories import (
    ObjectRepository,
    VersionRepository,
)
from engram.metadata.logical.services.delta_applier import (
    DeltaApplier,
    DeltaApplyError,
)
from engram.application.resolution import (
    VersionChunkRefResolver,
    VersionChunkRefResolutionError,
)
from engram.metadata.pending.repositories.object_pending_heads import (
    ObjectPendingHeadConflictError,
)
from engram.metadata.repositories.errors import RecordAlreadyExistsError


class VersionAdmissionError(Exception):
    """Base error raised while admitting a Version Candidate."""


class AdmissionObjectNotFoundError(VersionAdmissionError):
    """The target Object does not exist."""


class AdmissionHeadConflictError(VersionAdmissionError):
    """The candidate does not extend the current Pending/Committed Head."""


class InvalidVersionCandidateError(VersionAdmissionError):
    """The supplied Version Candidate is inconsistent or invalid."""


class InvalidVersionSignatureError(VersionAdmissionError):
    """The Version Manifest signature is invalid."""


class InvalidStorageSubmissionSignatureError(VersionAdmissionError):
    """The Storage Submission signature is invalid."""


class PendingVersionAlreadyExistsError(VersionAdmissionError):
    """The candidate Version ID is already pending for this Object."""


class PendingChainCorruptionError(VersionAdmissionError):
    """The stored Pending Head does not reference a valid Pending Version."""


class AdmissionPersistenceError(VersionAdmissionError):
    """Failed to persist the Pending Version and Pending Head atomically."""


class VersionAdmissionStatus(Enum):
    ADMITTED = "admitted"
    ALREADY_ADMITTED = "already_admitted"


@dataclass(frozen=True, slots=True)
class VersionAdmissionResult:
    pending_version: PendingVersion
    status: VersionAdmissionStatus


class VersionAdmissionCoordinator:
    """
    Validates and admits a signed Version Candidate into the Pending chain.

    Admission does not receive ciphertext, create Generations, or modify
    committed logical metadata.

    Operations are serialized per Object using a shared ObjectLockManager.
    """

    def __init__(
        self,
        db: MetadataDB,
        *,
        lock_manager: ObjectLockManager,
        version_signature_verifier: VersionSignatureVerifier,
        storage_submission_verifier: StorageSubmissionVerifier,
        commitment_service: VersionCommitmentService | None = None,
        object_repository: ObjectRepository | None = None,
        version_repository: VersionRepository | None = None,
        pending_version_repository: PendingVersionRepository | None = None,
        pending_head_repository: ObjectPendingHeadRepository | None = None,
        chunk_ref_resolver: VersionChunkRefResolver | None = None,
        delta_applier: DeltaApplier | None = None,
        clock_ms: Callable[[], int] | None = None,
    ) -> None:
        if db is None:
            raise TypeError("db is required")

        if not isinstance(lock_manager, ObjectLockManager):
            raise TypeError("lock_manager must be an ObjectLockManager")

        if not callable(getattr(version_signature_verifier, "verify", None)):
            raise TypeError("version_signature_verifier must provide verify()")

        if not callable(getattr(storage_submission_verifier, "verify", None)):
            raise TypeError("storage_submission_verifier must provide verify()")

        self._db = db
        self._lock_manager = lock_manager

        self._commitments = commitment_service or VersionCommitmentService()

        self._version_signature_verifier = version_signature_verifier
        self._submission_signature_verifier = storage_submission_verifier

        self._objects = object_repository or ObjectRepository(db)
        self._versions = version_repository or VersionRepository(db)

        self._pending_versions = pending_version_repository or PendingVersionRepository(
            db
        )
        self._pending_heads = pending_head_repository or ObjectPendingHeadRepository(db)
        if chunk_ref_resolver is None:
            raise TypeError(
                "chunk_ref_resolver is required for Delta semantic validation"
            )
        self._chunk_ref_resolver = chunk_ref_resolver
        self._delta_applier = delta_applier or DeltaApplier()

        self._clock_ms = clock_ms or (lambda: time_ns() // 1_000_000)

    def admit(
        self,
        version: Version,
        delta: VersionDelta,
        submission: StorageSubmission,
    ) -> VersionAdmissionResult:
        """
        Validate and persist a Version Candidate.

        Returns the newly admitted PendingVersion.
        """

        self._validate_input_types(version, delta, submission)

        object_id = version.object_id

        with self._lock_manager.lock_for(object_id):
            obj = self._objects.get(object_id)

            if obj is None:
                raise AdmissionObjectNotFoundError(
                    f"Object {object_id!r} does not exist"
                )

            # Check if the candidate has been already processed
            existing = self._pending_versions.get_by_version_id(
                object_id,
                version.version_id,
            )

            if existing is not None:
                if self._is_exact_retry(
                    existing=existing,
                    version=version,
                    delta=delta,
                    submission=submission,
                ):
                    return VersionAdmissionResult(
                        pending_version=existing,
                        status=VersionAdmissionStatus.ALREADY_ADMITTED,
                    )

                if existing.commit_status not in {
                    PendingCommitStatus.FAILED,
                    PendingCommitStatus.CANCELLED,
                }:
                    raise PendingVersionAlreadyExistsError(...)

            current_pending_head = self._pending_heads.get(object_id)

            parent = self._resolve_parent(
                obj=obj,
                pending_head=current_pending_head,
            )

            self._validate_candidate(
                obj=obj,
                parent=parent,
                pending_head=current_pending_head,
                version=version,
                delta=delta,
                submission=submission,
            )

            self._validate_delta_semantics(
                obj=obj,
                pending_head=current_pending_head,
                delta=delta,
            )

            self._verify_signatures(
                version=version,
                submission=submission,
            )

            existing_pending = self._pending_versions.get_by_version_id(
                object_id, version.version_id
            )
            if existing_pending is not None and not (
                existing_pending.version.sequence == version.sequence
                and existing_pending.commit_status
                in {PendingCommitStatus.FAILED, PendingCommitStatus.CANCELLED}
            ):
                raise PendingVersionAlreadyExistsError(
                    f"Version {version.version_id!r} is already pending"
                )

            if (
                self._versions.get_by_version_id(object_id, version.version_id)
                is not None
            ):
                raise InvalidVersionCandidateError(
                    f"Version {version.version_id!r} already exists"
                )

            admitted_at = self._clock_ms()

            if (
                isinstance(admitted_at, bool)
                or not isinstance(admitted_at, int)
                or admitted_at < 0
            ):
                raise ValueError("clock_ms must return a non-negative integer")

            pending_version = PendingVersion(
                version=version,
                delta=delta,
                storage_submission=submission,
                admitted_at=admitted_at,
            )

            new_pending_head = ObjectPendingHead(
                object_id=object_id,
                pending_version_id=version.version_id,
                sequence=version.sequence,
            )

            self._persist(
                pending_version=pending_version,
                new_pending_head=new_pending_head,
                expected_pending_head=current_pending_head,
            )

            return VersionAdmissionResult(
                pending_version=pending_version, status=VersionAdmissionStatus.ADMITTED
            )

    @staticmethod
    def _validate_input_types(
        version: Version,
        delta: VersionDelta,
        submission: StorageSubmission,
    ) -> None:
        if not isinstance(version, Version):
            raise TypeError("version must be a Version")

        if not isinstance(delta, VersionDelta):
            raise TypeError("delta must be a VersionDelta")

        if not isinstance(submission, StorageSubmission):
            raise TypeError("submission must be a StorageSubmission")

    def _resolve_parent(
        self,
        *,
        obj: Object,
        pending_head: ObjectPendingHead | None,
    ) -> Version | None:
        """
        Resolve the immediate parent from Pending Head or Committed Head.
        """

        if pending_head is not None:
            if pending_head.object_id != obj.object_id:
                raise PendingChainCorruptionError(
                    "Pending Head object_id does not match Object"
                )

            if pending_head.sequence <= obj.head_sequence:
                raise PendingChainCorruptionError(
                    "Pending Head sequence must be greater than "
                    "the committed Head sequence"
                )

            pending_parent = self._pending_versions.get_by_version_id(
                obj.object_id,
                pending_head.pending_version_id,
            )

            if pending_parent is None:
                raise PendingChainCorruptionError(
                    "Pending Head references a missing Pending Version"
                )

            parent_version = pending_parent.version

            if (
                parent_version.sequence != pending_head.sequence
                or parent_version.object_id != obj.object_id
                or parent_version.version_id != pending_head.pending_version_id
            ):
                raise PendingChainCorruptionError(
                    "Pending Head does not match its Pending Version"
                )

            if pending_parent.commit_status is not PendingCommitStatus.PENDING:
                raise PendingChainCorruptionError(
                    "Pending Head references a non-pending Version"
                )

            return parent_version

        if obj.head_sequence == 0:
            if obj.head_version_id is not None:
                raise PendingChainCorruptionError(
                    "Empty committed Head must not have a Version ID"
                )
            return None

        parent = self._versions.get(
            obj.object_id,
            obj.head_sequence,
        )

        if parent is None or parent.version_id != obj.head_version_id:
            raise PendingChainCorruptionError(
                "Committed Object Head does not reference a valid Version"
            )

        return parent

    def _validate_candidate(
        self,
        *,
        obj: Object,
        parent: Version | None,
        pending_head: ObjectPendingHead | None,
        version: Version,
        delta: VersionDelta,
        submission: StorageSubmission,
    ) -> None:
        if version.object_id != obj.object_id:
            raise InvalidVersionCandidateError(
                "Version object_id does not match Object"
            )

        if delta.object_id != obj.object_id:
            raise InvalidVersionCandidateError("Delta object_id does not match Object")

        if version.version_id != delta.version_id or version.sequence != delta.sequence:
            raise InvalidVersionCandidateError(
                "Version and Delta identity/sequence must match"
            )

        if version.created_at != delta.created_at:
            raise InvalidVersionCandidateError(
                "Version and Delta timestamps must match"
            )

        if submission.version_id != version.version_id:
            raise InvalidVersionCandidateError(
                "Storage Submission version_id does not match Version"
            )

        expected_sequence = (
            pending_head.sequence + 1
            if pending_head is not None
            else obj.head_sequence + 1
        )

        if version.sequence != expected_sequence:
            raise AdmissionHeadConflictError(
                f"Expected sequence {expected_sequence}, "
                f"received {version.sequence}"
            )

        expected_parent_id = parent.version_id if parent is not None else None

        if version.parent_version_id != expected_parent_id:
            raise AdmissionHeadConflictError(
                "Version parent does not match the current Head"
            )

        if parent is None:
            if version.previous_version_hash is not None:
                raise InvalidVersionCandidateError(
                    "First Version must not have a previous Version hash"
                )
        else:
            if version.created_at < parent.created_at:
                raise InvalidVersionCandidateError(
                    "Version timestamp must not be earlier than its parent"
                )

            expected_parent_hash = self._commitments.compute_manifest_hash(parent)

            if version.previous_version_hash != expected_parent_hash:
                raise InvalidVersionCandidateError(
                    "previous_version_hash does not match parent Version"
                )

        if version.created_at < obj.updated_at:
            raise InvalidVersionCandidateError(
                "Version timestamp must not be earlier than Object.updated_at"
            )

        if not self._commitments.verify_delta(version, delta):
            raise InvalidVersionCandidateError(
                "Version delta_root does not match the supplied Delta"
            )

    def _validate_delta_semantics(
        self,
        *,
        obj: Object,
        pending_head: ObjectPendingHead | None,
        delta: VersionDelta,
    ) -> None:
        """Apply the candidate Delta to its actual parent ChunkRef state.

        The base state is the latest committed Head when there is no Pending
        chain, otherwise it is the fully resolved state at the current Pending
        Head. This validates operations such as removing an unknown ChunkRef
        and reusing an existing OrderKey before the candidate is persisted.
        """
        try:
            if pending_head is not None:
                resolution = self._chunk_ref_resolver.resolve_pending(
                    obj.object_id,
                    pending_head.sequence,
                )
                current_refs = resolution.refs
            elif obj.head_sequence == 0:
                current_refs = ()
            else:
                resolution = self._chunk_ref_resolver.resolve_committed(
                    obj.object_id,
                    obj.head_sequence,
                )
                current_refs = resolution.refs
        except VersionChunkRefResolutionError as exc:
            raise PendingChainCorruptionError(
                "Unable to resolve the current ChunkRef state for Delta validation"
            ) from exc

        try:
            self._delta_applier.apply(current_refs, delta)
        except DeltaApplyError as exc:
            raise InvalidVersionCandidateError(
                f"VersionDelta is not applicable to its parent state: {exc}"
            ) from exc

    def _verify_signatures(
        self,
        *,
        version: Version,
        submission: StorageSubmission,
    ) -> None:
        public_key = version.writer_public_key

        try:
            valid_version_signature = self._version_signature_verifier.verify(
                version,
                public_key,
            )
        except Exception as exc:
            raise InvalidVersionSignatureError(
                "Failed to verify Version signature"
            ) from exc

        if valid_version_signature is not True:
            raise InvalidVersionSignatureError("Version Ed25519 signature is invalid")

        try:
            valid_submission_signature = self._submission_signature_verifier.verify(
                version,
                submission,
                public_key,
            )
        except Exception as exc:
            raise InvalidStorageSubmissionSignatureError(
                "Failed to verify Storage Submission signature"
            ) from exc

        if valid_submission_signature is not True:
            raise InvalidStorageSubmissionSignatureError(
                "Storage Submission Ed25519 signature is invalid"
            )

    def _persist(
        self,
        *,
        pending_version: PendingVersion,
        new_pending_head: ObjectPendingHead,
        expected_pending_head: ObjectPendingHead | None,
    ) -> None:
        try:
            with self._db.batch() as batch:
                self._pending_versions.put_or_replace_terminal(
                    pending_version,
                    batch,
                )

                self._pending_heads.stage_update(
                    new_pending_head,
                    expected_head=expected_pending_head,
                    batch=batch,
                )

                batch.commit()

        except ObjectPendingHeadConflictError as exc:
            raise AdmissionHeadConflictError(
                "Object Pending Head changed during admission"
            ) from exc
        except RecordAlreadyExistsError as exc:
            raise PendingVersionAlreadyExistsError(
                "Pending Version already exists during admission"
            ) from exc
        except Exception as exc:
            raise AdmissionPersistenceError(
                "Failed to atomically persist Pending Version "
                "and Object Pending Head"
            ) from exc

    @staticmethod
    def _is_exact_retry(
        *,
        existing: PendingVersion,
        version: Version,
        delta: VersionDelta,
        submission: StorageSubmission,
    ) -> bool:
        return (
            existing.version == version
            and existing.delta == delta
            and existing.storage_submission == submission
        )
