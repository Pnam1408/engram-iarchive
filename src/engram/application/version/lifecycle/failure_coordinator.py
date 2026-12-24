from __future__ import annotations

from engram.application.coordination import ObjectLockManager
from engram.application.models import (
    CiphertextStatus,
    PendingCommitStatus,
    PendingStorageStatus,
    ObjectPendingHead,
)
from engram.application.registry import PendingChunkRegistry
from engram.metadata.database import MetadataDB
from engram.metadata.logical.repositories import ObjectRepository
from engram.metadata.pending.repositories import (
    ObjectPendingHeadRepository,
    PendingVersionRepository,
)

from .failure_models import (
    PendingVersionFailureReason,
    PendingVersionFailureResult,
)


class PendingVersionFailureError(RuntimeError):
    """Base error for terminalizing a failed Pending Version chain."""


class PendingVersionFailureIntegrityError(PendingVersionFailureError):
    """The Pending chain or its head is inconsistent with the failure target."""


class PendingVersionFailureCoordinator:
    """Atomically fail one Pending Version and cancel its dependent suffix.

    The Object Pending Head is rewound to the immediately preceding valid
    Pending Version, or deleted when the failed candidate directly followed
    the committed Object Head. Terminal records are retained and can be
    replaced by a corrected candidate at the same sequence during re-admission.
    """

    def __init__(
        self,
        db: MetadataDB,
        *,
        objects: ObjectRepository,
        pending_versions: PendingVersionRepository,
        pending_heads: ObjectPendingHeadRepository,
        lock_manager: ObjectLockManager,
        pending_chunk_registry: PendingChunkRegistry | None = None,
    ) -> None:
        for name, dependency in (
            ("db", db),
            ("objects", objects),
            ("pending_versions", pending_versions),
            ("pending_heads", pending_heads),
            ("lock_manager", lock_manager),
        ):
            if dependency is None:
                raise TypeError(f"{name} is required")
        if not callable(getattr(lock_manager, "lock_for", None)):
            raise TypeError("lock_manager must provide lock_for()")
        self._db = db
        self._objects = objects
        self._pending_versions = pending_versions
        self._pending_heads = pending_heads
        self._locks = lock_manager
        self._pending_chunks = pending_chunk_registry

    def reconcile_invalid_ciphertext(
        self, object_id: str, sequence: int
    ) -> PendingVersionFailureResult | None:
        """Resume failure handling if ingestion persisted INVALID before a crash.

        Ciphertext INVALID is written by ingestion before the separate failure
        transaction. This method closes that crash window on the next request.
        """
        if not isinstance(object_id, str) or not object_id.strip():
            raise ValueError("object_id must be a non-empty string")
        if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 1:
            raise ValueError("sequence must be an integer >= 1")
        current = self._pending_versions.get(object_id, sequence)
        if current is None:
            return None
        if current.ciphertext_status is not CiphertextStatus.INVALID:
            return None
        return self.fail_invalid_ciphertext(object_id, sequence)

    def fail_invalid_ciphertext(
        self, object_id: str, sequence: int
    ) -> PendingVersionFailureResult:
        return self._fail(
            object_id,
            sequence,
            PendingVersionFailureReason.INVALID_CIPHERTEXT,
        )

    def mark_unrecoverable_storage(
        self, object_id: str, sequence: int
    ) -> PendingVersionFailureResult:
        return self._fail(
            object_id,
            sequence,
            PendingVersionFailureReason.UNRECOVERABLE_STORAGE,
        )

    def _fail(
        self,
        object_id: str,
        sequence: int,
        reason: PendingVersionFailureReason,
    ) -> PendingVersionFailureResult:
        if not isinstance(object_id, str) or not object_id.strip():
            raise ValueError("object_id must be a non-empty string")
        if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 1:
            raise ValueError("sequence must be an integer >= 1")

        with self._locks.lock_for(object_id):
            obj = self._objects.get(object_id)
            if obj is None:
                raise PendingVersionFailureError(f"Object {object_id!r} does not exist")

            target = self._pending_versions.get(object_id, sequence)
            if target is None:
                raise PendingVersionFailureIntegrityError(
                    f"Pending Version {object_id!r}/{sequence} does not exist"
                )

            if target.commit_status is PendingCommitStatus.FAILED:
                return self._idempotent_result(object_id, target, reason)
            if target.commit_status is not PendingCommitStatus.PENDING:
                raise PendingVersionFailureIntegrityError(
                    "Only a PENDING Version can enter failure handling"
                )

            if reason is PendingVersionFailureReason.INVALID_CIPHERTEXT:
                if target.ciphertext_status is not CiphertextStatus.INVALID:
                    raise PendingVersionFailureIntegrityError(
                        "Invalid-ciphertext failure requires ciphertext_status=INVALID"
                    )
                if target.storage_status is not PendingStorageStatus.NOT_STARTED:
                    raise PendingVersionFailureIntegrityError(
                        "Invalid ciphertext cannot have entered physical storage processing"
                    )
                target_ciphertext = CiphertextStatus.INVALID
                target_storage = PendingStorageStatus.NOT_STARTED
            else:
                if target.ciphertext_status is not CiphertextStatus.VERIFIED:
                    raise PendingVersionFailureIntegrityError(
                        "Unrecoverable storage requires VERIFIED ciphertext"
                    )
                if target.storage_status not in {
                    PendingStorageStatus.IN_PROGRESS,
                    PendingStorageStatus.UNRECOVERABLE,
                }:
                    raise PendingVersionFailureIntegrityError(
                        "Only IN_PROGRESS storage can become UNRECOVERABLE"
                    )
                target_ciphertext = CiphertextStatus.VERIFIED
                target_storage = PendingStorageStatus.UNRECOVERABLE

            current_head = self._pending_heads.get(object_id)
            if current_head is None or current_head.sequence < sequence:
                raise PendingVersionFailureIntegrityError(
                    "Object Pending Head does not include the failure target"
                )

            pending_suffix = self._pending_versions.list_for_object(
                object_id,
                start_sequence=sequence,
            )
            by_sequence = {item.version.sequence: item for item in pending_suffix}
            if by_sequence.get(sequence) != target:
                raise PendingVersionFailureIntegrityError(
                    "Failure target is inconsistent with the Pending chain"
                )

            expected_sequences = tuple(range(sequence, current_head.sequence + 1))
            if any(item not in by_sequence for item in expected_sequences):
                raise PendingVersionFailureIntegrityError(
                    "Pending chain contains a gap after the failure target"
                )

            cancelled_ids: list[str] = []
            for descendant_sequence in expected_sequences[1:]:
                descendant = by_sequence[descendant_sequence]
                if descendant.commit_status is PendingCommitStatus.COMMITTED:
                    raise PendingVersionFailureIntegrityError(
                        "A descendant is already committed beyond an uncommitted failure"
                    )
                if descendant.commit_status not in {
                    PendingCommitStatus.PENDING,
                    PendingCommitStatus.CANCELLED,
                }:
                    raise PendingVersionFailureIntegrityError(
                        "Pending suffix contains an unexpected terminal state"
                    )
                if descendant.commit_status is PendingCommitStatus.PENDING:
                    cancelled_ids.append(descendant.version.version_id)

            previous_sequence = sequence - 1
            if previous_sequence > obj.head_sequence:
                previous = self._pending_versions.get(object_id, previous_sequence)
                if previous is None or previous.commit_status is not PendingCommitStatus.PENDING:
                    raise PendingVersionFailureIntegrityError(
                        "The predecessor Pending Version is missing or terminal"
                    )
                rewound_head = ObjectPendingHead(
                    object_id=object_id,
                    pending_version_id=previous.version.version_id,
                    sequence=previous_sequence,
                )
            elif previous_sequence == obj.head_sequence:
                rewound_head = None
            else:
                raise PendingVersionFailureIntegrityError(
                    "Failure target precedes the committed Object Head"
                )

            try:
                with self._db.batch() as batch:
                    self._pending_versions.update_status(
                        object_id,
                        sequence,
                        ciphertext_status=target_ciphertext,
                        storage_status=target_storage,
                        commit_status=PendingCommitStatus.FAILED,
                        batch=batch,
                    )
                    for descendant_sequence in expected_sequences[1:]:
                        descendant = by_sequence[descendant_sequence]
                        if descendant.commit_status is PendingCommitStatus.PENDING:
                            self._pending_versions.update_status(
                                object_id,
                                descendant_sequence,
                                commit_status=PendingCommitStatus.CANCELLED,
                                batch=batch,
                            )
                    if rewound_head is None:
                        self._pending_heads.delete(
                            object_id,
                            expected_head=current_head,
                            batch=batch,
                        )
                    else:
                        self._pending_heads.stage_rewind(
                            rewound_head,
                            expected_head=current_head,
                            batch=batch,
                        )
                    if self._pending_chunks is not None:
                        for item in pending_suffix:
                            self._pending_chunks.stage_unregister_submission(
                                object_id,
                                item.version.version_id,
                                batch,
                            )
                    batch.commit()
            except Exception as exc:
                raise PendingVersionFailureError(
                    f"Failed to atomically fail Pending Version {object_id!r}/{sequence}"
                ) from exc

            return PendingVersionFailureResult(
                object_id=object_id,
                failed_version_id=target.version.version_id,
                failed_sequence=sequence,
                reason=reason,
                cancelled_version_ids=tuple(cancelled_ids),
                rewound_head_version_id=(
                    rewound_head.pending_version_id if rewound_head is not None else None
                ),
                rewound_head_sequence=(
                    rewound_head.sequence if rewound_head is not None else obj.head_sequence
                ),
            )

    def _idempotent_result(self, object_id, target, reason):
        if reason is PendingVersionFailureReason.INVALID_CIPHERTEXT:
            valid = target.ciphertext_status is CiphertextStatus.INVALID
        else:
            valid = target.storage_status is PendingStorageStatus.UNRECOVERABLE
        if not valid:
            raise PendingVersionFailureIntegrityError(
                "Existing FAILED status does not match requested failure reason"
            )
        head = self._pending_heads.get(object_id)
        return PendingVersionFailureResult(
            object_id=object_id,
            failed_version_id=target.version.version_id,
            failed_sequence=target.version.sequence,
            reason=reason,
            cancelled_version_ids=(),
            rewound_head_version_id=head.pending_version_id if head else None,
            rewound_head_sequence=head.sequence if head else 0,
        )
