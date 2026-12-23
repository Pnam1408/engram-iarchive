from __future__ import annotations

from engram.application.models import (
    CiphertextStatus,
    PendingCommitStatus,
    PendingStorageStatus,
)
from engram.application.services.version_commit import (
    PhysicalReadinessError,
    PendingVersionCommitError,
    VersionCommitCoordinator,
    VersionHeadConflictError,
)
from engram.metadata.logical.repositories import ObjectRepository
from engram.metadata.pending.repositories import PendingVersionRepository

from .commit_models import PendingVersionCommitResult


class PendingVersionCommitCoordinatorError(Exception):
    """Base error raised while committing an Object's Pending Version chain."""


class PendingVersionChainGapError(PendingVersionCommitCoordinatorError):
    """A later Pending Version exists but the next sequence is missing."""


class PendingVersionCommitCoordinator:
    """Commit the contiguous READY prefix of an Object's Pending Version chain.

    This coordinator selects candidates in logical sequence order. The
    VersionCommitCoordinator owns the per-Object lock, final physical-readiness
    check, and atomic logical + Pending metadata transaction.
    """

    def __init__(
        self,
        *,
        objects: ObjectRepository,
        pending_versions: PendingVersionRepository,
        version_commit: VersionCommitCoordinator,
    ) -> None:
        for name, dependency in (
            ("objects", objects),
            ("pending_versions", pending_versions),
            ("version_commit", version_commit),
        ):
            if dependency is None:
                raise TypeError(f"{name} is required")
        if not callable(getattr(objects, "get", None)):
            raise TypeError("objects must provide get()")
        if not callable(getattr(pending_versions, "get", None)) or not callable(
            getattr(pending_versions, "list_for_object", None)
        ):
            raise TypeError("pending_versions must provide get() and list_for_object()")
        if not callable(getattr(version_commit, "commit_pending", None)):
            raise TypeError("version_commit must provide commit_pending()")

        self._objects = objects
        self._pending_versions = pending_versions
        self._version_commit = version_commit

    def commit_ready_prefix(
        self,
        object_id: str,
        *,
        limit: int | None = None,
    ) -> PendingVersionCommitResult:
        if not isinstance(object_id, str) or not object_id.strip():
            raise ValueError("object_id must be a non-empty string")
        if limit is not None and (
            isinstance(limit, bool) or not isinstance(limit, int) or limit < 1
        ):
            raise ValueError("limit must be an integer >= 1 or None")

        committed: list[str] = []
        conflict_retries = 0
        while limit is None or len(committed) < limit:
            obj = self._objects.get(object_id)
            if obj is None:
                raise PendingVersionCommitCoordinatorError(
                    f"Object {object_id!r} does not exist"
                )

            next_sequence = obj.head_sequence + 1
            pending = self._pending_versions.get(object_id, next_sequence)
            if pending is None:
                later = self._pending_versions.list_for_object(
                    object_id,
                    start_sequence=next_sequence + 1,
                    limit=1,
                )
                if later:
                    raise PendingVersionChainGapError(
                        f"Missing Pending Version sequence {next_sequence} while "
                        f"sequence {later[0].version.sequence} exists"
                    )
                return PendingVersionCommitResult(
                    object_id=object_id,
                    committed_version_ids=tuple(committed),
                )

            if pending.commit_status is not PendingCommitStatus.PENDING:
                return self._blocked(
                    object_id,
                    committed,
                    next_sequence,
                    f"Pending commit status is {pending.commit_status.value}",
                )
            if pending.ciphertext_status is not CiphertextStatus.VERIFIED:
                return self._blocked(
                    object_id,
                    committed,
                    next_sequence,
                    f"Ciphertext status is {pending.ciphertext_status.value}",
                )
            if pending.storage_status is not PendingStorageStatus.READY:
                return self._blocked(
                    object_id,
                    committed,
                    next_sequence,
                    f"Storage status is {pending.storage_status.value}",
                )

            try:
                version = self._version_commit.commit_pending(
                    object_id,
                    next_sequence,
                    expected_head_sequence=obj.head_sequence,
                )
            except VersionHeadConflictError:
                # Another worker may have committed this sequence after our
                # read. Re-read the Object Head and continue from its successor.
                conflict_retries += 1
                if conflict_retries > 8:
                    return self._blocked(
                        object_id,
                        committed,
                        next_sequence,
                        "Object Head kept changing during ordered commit",
                    )
                continue
            except PhysicalReadinessError as exc:
                return self._blocked(
                    object_id,
                    committed,
                    next_sequence,
                    str(exc),
                )
            except PendingVersionCommitError as exc:
                return self._blocked(
                    object_id,
                    committed,
                    next_sequence,
                    str(exc),
                )

            conflict_retries = 0
            committed.append(version.version_id)

        return PendingVersionCommitResult(
            object_id=object_id,
            committed_version_ids=tuple(committed),
        )

    @staticmethod
    def _blocked(
        object_id: str,
        committed: list[str],
        sequence: int,
        reason: str,
    ) -> PendingVersionCommitResult:
        return PendingVersionCommitResult(
            object_id=object_id,
            committed_version_ids=tuple(committed),
            blocked_sequence=sequence,
            blocked_reason=reason,
        )
