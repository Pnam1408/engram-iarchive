from __future__ import annotations

from engram.application.models.pending_version import PendingCommitStatus
from engram.application.ports.recovery_context import ObjectRecoveryContext
from engram.metadata.logical.models import ChunkRef
from engram.metadata.logical.services.delta_applier import (
    DeltaApplier,
    DeltaApplyError,
)

from engram.client.models import (
    ClientChunkIndexEntry,
    ClientChunkStatus,
    ClientObjectState,
    ClientPendingVersion,
    ClientReconciliationPlan,
)


class ClientStateRecoveryError(Exception):
    """Base error raised when an Application recovery snapshot is unusable."""


class RecoveryContextConsistencyError(ClientStateRecoveryError):
    """The committed and pending portions of a recovery context disagree."""


class PendingVersionChainRecoveryError(ClientStateRecoveryError):
    """The pending Version chain cannot be replayed from the committed snapshot."""


class PendingChunkRecoveryError(ClientStateRecoveryError):
    """A staged pending Chunk cannot safely restore the local dedup index."""


class ClientStateRecoveryBuilder:
    """Pure builder that reconstructs Client state without repository access."""

    def __init__(self, delta_applier: DeltaApplier | None = None) -> None:
        self._delta_applier = delta_applier or DeltaApplier()

    def build(self, context: ObjectRecoveryContext) -> ClientReconciliationPlan:
        if not isinstance(context, ObjectRecoveryContext):
            raise TypeError("context must be an ObjectRecoveryContext")

        self._validate_context(context)

        committed = context.committed_context
        pending_state = context.pending_state
        object_id = committed.object_id

        current_refs: tuple[ChunkRef, ...] = tuple(
            entry.chunk_ref for entry in committed.active_chunks
        )
        previous_version_id = committed.head_version_id
        expected_sequence = committed.head_sequence + 1
        recovered_pending: list[ClientPendingVersion] = []
        pending_by_id = {}

        status_by_id = {
            item.version_id: item for item in pending_state.pending_versions
        }

        for recovery_entry in context.pending_versions:
            version = recovery_entry.version
            delta = recovery_entry.delta
            status = status_by_id.get(version.version_id)

            if status is None:
                raise RecoveryContextConsistencyError(
                    f"Pending Version {version.version_id} is missing from lifecycle snapshot"
                )
            if (
                status.sequence != version.sequence
                or status.parent_version_id != version.parent_version_id
                or status.admitted_at != recovery_entry.admitted_at
                or status.ciphertext_status is not recovery_entry.ciphertext_status
                or status.storage_status is not recovery_entry.storage_status
                or status.commit_status is not recovery_entry.commit_status
            ):
                raise RecoveryContextConsistencyError(
                    f"Lifecycle metadata disagrees for Version {version.version_id}"
                )

            if version.object_id != object_id:
                raise PendingVersionChainRecoveryError(
                    f"Version {version.version_id} belongs to another Object"
                )
            if version.sequence != expected_sequence:
                raise PendingVersionChainRecoveryError(
                    "Pending Version sequences are not contiguous after committed head"
                )
            if version.parent_version_id != previous_version_id:
                raise PendingVersionChainRecoveryError(
                    f"Pending Version {version.version_id} has an unexpected parent"
                )
            if (
                delta.object_id != object_id
                or delta.version_id != version.version_id
                or delta.sequence != version.sequence
            ):
                raise PendingVersionChainRecoveryError(
                    f"VersionDelta identity disagrees for Version {version.version_id}"
                )

            try:
                resulting_refs = self._delta_applier.apply(current_refs, delta)
                pending = ClientPendingVersion(
                    version=version,
                    resulting_chunk_refs=resulting_refs,
                    accepted_at=recovery_entry.admitted_at,
                )
            except (DeltaApplyError, TypeError, ValueError) as exc:
                raise PendingVersionChainRecoveryError(
                    f"Cannot replay pending Version {version.version_id}: {exc}"
                ) from exc

            recovered_pending.append(pending)
            pending_by_id[version.version_id] = recovery_entry
            current_refs = resulting_refs
            previous_version_id = version.version_id
            expected_sequence += 1

        expected_pending_head_id = (
            recovered_pending[-1].version.version_id if recovered_pending else None
        )
        expected_pending_head_sequence = (
            recovered_pending[-1].version.sequence if recovered_pending else 0
        )
        if (
            pending_state.pending_head_version_id != expected_pending_head_id
            or pending_state.pending_head_sequence != expected_pending_head_sequence
        ):
            raise RecoveryContextConsistencyError(
                "Replayed pending chain does not match the authoritative pending head"
            )

        try:
            object_state = ClientObjectState(
                object_id=object_id,
                committed_head_version=committed.head_version,
                committed_chunk_refs=tuple(
                    entry.chunk_ref for entry in committed.active_chunks
                ),
                pending_versions=tuple(recovered_pending),
            )
        except (TypeError, ValueError) as exc:
            raise RecoveryContextConsistencyError(
                f"Reconstructed ClientObjectState is invalid: {exc}"
            ) from exc

        pending_chunk_entries = self._build_pending_chunk_entries(
            context=context,
            pending_by_id=pending_by_id,
        )

        committed_version_ids = tuple(
            item.version_id
            for item in pending_state.pending_versions
            if item.commit_status is PendingCommitStatus.COMMITTED
        )
        invalidated_version_ids = tuple(
            item.version_id
            for item in pending_state.pending_versions
            if item.commit_status
            in (PendingCommitStatus.FAILED, PendingCommitStatus.CANCELLED)
        )

        return ClientReconciliationPlan(
            object_state=object_state,
            pending_chunk_entries=pending_chunk_entries,
            committed_version_ids=committed_version_ids,
            invalidated_version_ids=invalidated_version_ids,
            observed_at=context.observed_at,
        )

    @staticmethod
    def _validate_context(context: ObjectRecoveryContext) -> None:
        committed = context.committed_context
        pending_state = context.pending_state

        if committed.object_id != pending_state.object_id:
            raise RecoveryContextConsistencyError(
                "Committed and pending snapshots reference different Objects"
            )
        if context.observed_at != pending_state.observed_at:
            raise RecoveryContextConsistencyError(
                "Recovery context and pending snapshot observation times differ"
            )
        if (
            committed.head_version_id != pending_state.committed_head_version_id
            or committed.head_sequence != pending_state.committed_head_sequence
        ):
            raise RecoveryContextConsistencyError(
                "Committed Object Head disagrees with pending lifecycle snapshot"
            )
        if committed.head_version is not None:
            if (
                committed.head_version.version_id != committed.head_version_id
                or committed.head_version.sequence != committed.head_sequence
            ):
                raise RecoveryContextConsistencyError(
                    "Committed Version does not match committed Object Head"
                )

        active_ids = tuple(
            item.version_id
            for item in pending_state.pending_versions
            if item.commit_status is PendingCommitStatus.PENDING
        )
        recovery_ids = tuple(
            item.version.version_id for item in context.pending_versions
        )
        if active_ids != recovery_ids:
            raise RecoveryContextConsistencyError(
                "Recovery entries do not exactly match the active pending chain"
            )

    @staticmethod
    def _build_pending_chunk_entries(
        context: ObjectRecoveryContext,
        pending_by_id: dict,
    ) -> tuple[ClientChunkIndexEntry, ...]:
        object_id = context.committed_context.object_id
        committed_chunks = {
            entry.chunk.chunk_id: entry.chunk
            for entry in context.committed_context.active_chunks
        }
        dedup_keys: dict[tuple[bytes, int], str] = {
            (chunk.content_hash, chunk.plaintext_size): chunk_id
            for chunk_id, chunk in committed_chunks.items()
        }

        recovered: list[ClientChunkIndexEntry] = []
        seen_chunk_ids: set[str] = set()
        for chunk in context.recoverable_chunks:
            if chunk.object_id != object_id:
                raise PendingChunkRecoveryError(
                    f"Recoverable Chunk {chunk.chunk_id} belongs to another Object"
                )
            if chunk.chunk_id in seen_chunk_ids:
                raise PendingChunkRecoveryError(
                    f"Recoverable Chunk {chunk.chunk_id} is listed more than once"
                )
            seen_chunk_ids.add(chunk.chunk_id)

            if chunk.chunk_id in committed_chunks:
                raise PendingChunkRecoveryError(
                    f"Committed Chunk {chunk.chunk_id} must not be restored as PENDING"
                )

            origin = pending_by_id.get(chunk.origin_version_id)
            if origin is None:
                raise PendingChunkRecoveryError(
                    f"Chunk {chunk.chunk_id} references a non-active origin Version"
                )
            if not any(
                ref.chunk_id == chunk.chunk_id for ref in origin.delta.added_chunks
            ):
                raise PendingChunkRecoveryError(
                    f"Chunk {chunk.chunk_id} was not introduced by origin Version "
                    f"{chunk.origin_version_id}"
                )

            dedup_key = (chunk.content_hash, chunk.plaintext_size)
            previous_chunk_id = dedup_keys.get(dedup_key)
            if previous_chunk_id is not None and previous_chunk_id != chunk.chunk_id:
                raise PendingChunkRecoveryError(
                    "Different ChunkIDs share the same Object-scoped dedup key"
                )
            dedup_keys[dedup_key] = chunk.chunk_id

            try:
                entry = ClientChunkIndexEntry(
                    object_id=chunk.object_id,
                    chunk_id=chunk.chunk_id,
                    content_hash=chunk.content_hash,
                    plaintext_size=chunk.plaintext_size,
                    origin_version_id=chunk.origin_version_id,
                    status=ClientChunkStatus.PENDING,
                    created_at=origin.version.created_at,
                    accepted_at=origin.admitted_at,
                )
            except (TypeError, ValueError) as exc:
                raise PendingChunkRecoveryError(
                    f"Invalid recovered metadata for Chunk {chunk.chunk_id}: {exc}"
                ) from exc
            recovered.append(entry)

        return tuple(recovered)
