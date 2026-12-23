from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Callable

from engram.commitment.version import VersionCommitmentService
from engram.metadata.logical.models import ChunkRef, Version
from engram.metadata.logical.repositories import (
    ChunkRepository,
    ObjectChunkIndexRepository,
    ObjectRepository,
    VersionRepository,
)
from engram.metadata.logical.services.delta_applier import DeltaApplier, DeltaApplyError
from engram.metadata.logical.services.object_chunk_index_rebuilder import (
    ObjectChunkIndexRebuilder,
    ObjectChunkIndexRebuildError,
)
from engram.metadata.logical.services.version_signer import verify_ed25519_signature
from engram.metadata.pending.repositories import (
    ObjectPendingHeadRepository,
    PendingVersionRepository,
)
from engram.application.models import PendingCommitStatus


class VersionChunkRefResolutionError(Exception):
    """Base error raised while resolving a Version's complete ChunkRef state."""


class VersionChunkRefTargetError(VersionChunkRefResolutionError):
    """The requested committed or pending Version does not exist or is out of range."""


class VersionChunkRefHistoryError(VersionChunkRefResolutionError):
    """The committed or pending Version chain is incomplete or inconsistent."""


class VersionChunkRefConflictError(VersionChunkRefResolutionError):
    """The Object or Pending Head changed while the state was being resolved."""


class VersionChunkRefIntegrityError(VersionChunkRefResolutionError):
    """The materialized index or Chunk catalog failed integrity checks."""


class ChunkRefResolutionSource(str, Enum):
    HEAD_INDEX = "head_index"
    COMMITTED_HISTORY = "committed_history"
    PENDING_CHAIN = "pending_chain"


@dataclass(frozen=True, slots=True)
class VersionChunkRefResolution:
    object_id: str
    version_id: str
    sequence: int
    refs: tuple[ChunkRef, ...]
    source: ChunkRefResolutionSource
    checkpoint_sequence: int | None = None
    replayed_versions: int = 0
    applied_pending_versions: int = 0

    @property
    def chunk_ref_count(self) -> int:
        return len(self.refs)

    @property
    def chunk_ids(self) -> frozenset[str]:
        return frozenset(ref.chunk_id for ref in self.refs)


class VersionChunkRefResolver:
    """Resolve the complete ordered ChunkRef state for committed and pending Versions.

    Committed history is reconstructed by ObjectChunkIndexRebuilder. The current
    Object Head may use the transactionally maintained ObjectChunkIndex as a fast
    path. Pending history starts from the committed Object Head and applies every
    contiguous PendingVersion Delta up to the requested sequence.
    """

    def __init__(
        self,
        *,
        objects: ObjectRepository,
        versions: VersionRepository,
        index: ObjectChunkIndexRepository,
        chunks: ChunkRepository,
        rebuilder: ObjectChunkIndexRebuilder,
        pending_versions: PendingVersionRepository | None = None,
        pending_heads: ObjectPendingHeadRepository | None = None,
        commitment_service: VersionCommitmentService | None = None,
        delta_applier: DeltaApplier | None = None,
        signature_verifier: Callable[[bytes, bytes, bytes], bool] | None = None,
    ) -> None:
        required = {
            "objects": objects,
            "versions": versions,
            "index": index,
            "chunks": chunks,
            "rebuilder": rebuilder,
        }
        missing = [name for name, value in required.items() if value is None]
        if missing:
            raise TypeError(f"Missing required dependencies: {', '.join(missing)}")
        if (pending_versions is None) != (pending_heads is None):
            raise TypeError(
                "pending_versions and pending_heads must be supplied together"
            )

        self._objects = objects
        self._versions = versions
        self._index = index
        self._chunks = chunks
        self._rebuilder = rebuilder
        self._pending_versions = pending_versions
        self._pending_heads = pending_heads
        self._commitments = commitment_service or VersionCommitmentService()
        self._applier = delta_applier or DeltaApplier()
        self._verify_signature = signature_verifier or verify_ed25519_signature

    def resolve_committed(
        self,
        object_id: str,
        sequence: int,
    ) -> VersionChunkRefResolution:
        self._validate_identity(object_id, sequence)
        obj_before = self._objects.get(object_id)
        if obj_before is None:
            raise VersionChunkRefTargetError(f"Object {object_id!r} does not exist")
        if sequence > obj_before.head_sequence:
            raise VersionChunkRefTargetError(
                f"Requested sequence {sequence} exceeds committed Head "
                f"{obj_before.head_sequence}"
            )

        version = self._versions.get(object_id, sequence)
        if version is None:
            raise VersionChunkRefHistoryError(
                f"Missing committed Version at sequence {sequence}"
            )
        if version.object_id != object_id or version.sequence != sequence:
            raise VersionChunkRefHistoryError("Stored Version identity mismatch")
        if sequence == obj_before.head_sequence:
            if version.version_id != obj_before.head_version_id:
                raise VersionChunkRefHistoryError(
                    "Object Head does not reference the requested Version"
                )
            fast_result = self._try_resolve_head_index(
                object_id=object_id,
                sequence=sequence,
                version=version,
                object_snapshot=obj_before,
            )
            if fast_result is not None:
                return fast_result

        try:
            rebuilt = self._rebuilder.reconstruct(object_id, sequence)
        except ObjectChunkIndexRebuildError:
            raise
        if rebuilt.version_id != version.version_id:
            raise VersionChunkRefHistoryError(
                "Reconstructed ChunkRef state is bound to another Version"
            )
        return VersionChunkRefResolution(
            object_id=object_id,
            version_id=version.version_id,
            sequence=sequence,
            refs=rebuilt.refs,
            source=ChunkRefResolutionSource.COMMITTED_HISTORY,
            checkpoint_sequence=rebuilt.checkpoint_sequence,
            replayed_versions=rebuilt.replayed_versions,
        )

    def resolve_pending(
        self,
        object_id: str,
        sequence: int,
    ) -> VersionChunkRefResolution:
        self._validate_identity(object_id, sequence)
        if self._pending_versions is None or self._pending_heads is None:
            raise TypeError(
                "Pending resolution requires pending_versions and pending_heads"
            )

        object_before = self._objects.get(object_id)
        if object_before is None:
            raise VersionChunkRefTargetError(f"Object {object_id!r} does not exist")
        pending_head_before = self._pending_heads.get(object_id)
        if pending_head_before is None:
            raise VersionChunkRefTargetError(
                f"Object {object_id!r} has no Pending Head"
            )
        if sequence <= object_before.head_sequence:
            raise VersionChunkRefTargetError(
                "Requested sequence is already committed; use resolve_committed()"
            )
        if sequence > pending_head_before.sequence:
            raise VersionChunkRefTargetError(
                f"Requested sequence {sequence} exceeds Pending Head "
                f"{pending_head_before.sequence}"
            )

        # A pending chain is always based on the latest committed Object Head.
        base_sequence = object_before.head_sequence
        if base_sequence == 0:
            parent: Version | None = None
            refs: tuple[ChunkRef, ...] = ()
        else:
            committed = self.resolve_committed(object_id, base_sequence)
            parent = self._versions.get(object_id, base_sequence)
            if parent is None or parent.version_id != object_before.head_version_id:
                raise VersionChunkRefHistoryError(
                    "Committed Object Head does not reference a valid parent"
                )
            refs = committed.refs

        target_pending = self._pending_versions.get(object_id, sequence)
        if target_pending is None:
            raise VersionChunkRefHistoryError(
                f"Missing PendingVersion at sequence {sequence}"
            )

        head_pending = self._pending_versions.get(
            object_id, pending_head_before.sequence
        )
        if (
            head_pending is None
            or head_pending.version.version_id != pending_head_before.pending_version_id
        ):
            raise VersionChunkRefHistoryError(
                "Object Pending Head does not reference its PendingVersion"
            )

        pending_chain = self._pending_versions.list_for_object(
            object_id,
            start_sequence=base_sequence + 1,
            limit=sequence - base_sequence,
        )
        expected_count = sequence - base_sequence
        if len(pending_chain) != expected_count:
            raise VersionChunkRefHistoryError(
                f"Pending chain is incomplete: expected {expected_count} records, "
                f"found {len(pending_chain)}"
            )

        applied = 0
        for expected_sequence, pending in enumerate(
            pending_chain, start=base_sequence + 1
        ):
            version = pending.version
            delta = pending.delta
            if version.object_id != object_id or version.sequence != expected_sequence:
                raise VersionChunkRefHistoryError(
                    f"PendingVersion identity/sequence mismatch at {expected_sequence}"
                )
            if (
                delta.object_id != object_id
                or delta.sequence != expected_sequence
                or delta.version_id != version.version_id
            ):
                raise VersionChunkRefHistoryError(
                    f"Pending Version/Delta mismatch at {expected_sequence}"
                )
            if version.created_at != delta.created_at:
                raise VersionChunkRefHistoryError(
                    f"Pending Version/Delta timestamp mismatch at {expected_sequence}"
                )
            if pending.commit_status is not PendingCommitStatus.PENDING:
                raise VersionChunkRefHistoryError(
                    f"PendingVersion {expected_sequence} is not pending: "
                    f"{pending.commit_status.value}"
                )
            if self._commitments.compute_delta_root(delta) != version.delta_root:
                raise VersionChunkRefHistoryError(
                    f"Pending delta_root mismatch at sequence {expected_sequence}"
                )

            if expected_sequence == 1:
                if parent is not None or version.parent_version_id is not None:
                    raise VersionChunkRefHistoryError(
                        "First Pending Version has an invalid parent"
                    )
                if version.previous_version_hash is not None:
                    raise VersionChunkRefHistoryError(
                        "First Pending Version has an unexpected previous hash"
                    )
            else:
                if parent is None:
                    raise VersionChunkRefHistoryError(
                        f"Missing parent before Pending Version {expected_sequence}"
                    )
                if version.parent_version_id != parent.version_id:
                    raise VersionChunkRefHistoryError(
                        f"Pending parent VersionID mismatch at {expected_sequence}"
                    )
                expected_parent_hash = self._commitments.compute_manifest_hash(parent)
                if version.previous_version_hash != expected_parent_hash:
                    raise VersionChunkRefHistoryError(
                        f"Pending previous_version_hash mismatch at {expected_sequence}"
                    )

            manifest_hash = self._commitments.compute_manifest_hash(version)
            if not self._verify_signature(
                version.writer_public_key, manifest_hash, version.signature
            ):
                raise VersionChunkRefIntegrityError(
                    f"Invalid Pending Version signature at sequence {expected_sequence}"
                )

            try:
                refs = self._applier.apply(refs, delta)
            except DeltaApplyError as exc:
                raise VersionChunkRefHistoryError(
                    f"Cannot apply Pending VersionDelta at {expected_sequence}"
                ) from exc
            parent = version
            applied += 1

        target_version = target_pending.version
        if parent is None or parent.version_id != target_version.version_id:
            raise VersionChunkRefHistoryError(
                "Resolved pending state does not match requested Version"
            )

        # Optimistic consistency check: neither committed Head nor Pending Head
        # may move while a multi-record chain is being read.
        if self._objects.get(object_id) != object_before:
            raise VersionChunkRefConflictError(
                "Committed Object Head changed during Pending resolution"
            )
        if self._pending_heads.get(object_id) != pending_head_before:
            raise VersionChunkRefConflictError(
                "Object Pending Head changed during Pending resolution"
            )
        if self._pending_versions.get(object_id, sequence) != target_pending:
            raise VersionChunkRefConflictError(
                "Requested PendingVersion changed during resolution"
            )

        return VersionChunkRefResolution(
            object_id=object_id,
            version_id=target_version.version_id,
            sequence=sequence,
            refs=refs,
            source=ChunkRefResolutionSource.PENDING_CHAIN,
            checkpoint_sequence=None,
            replayed_versions=0,
            applied_pending_versions=applied,
        )

    def _try_resolve_head_index(
        self,
        *,
        object_id: str,
        sequence: int,
        version: Version,
        object_snapshot,
    ) -> VersionChunkRefResolution | None:
        try:
            index_sequence = self._index.get_sequence(object_id)
            if index_sequence != sequence:
                return None
            refs = self._index.list_for_object(object_id)
            self._validate_chunk_catalog(object_id, refs)
        except Exception:
            # ObjectChunkIndex is a rebuildable materialized view. A missing,
            # stale, or corrupt index must not prevent reconstruction from the
            # committed Version/Checkpoint history.
            return None

        if self._objects.get(object_id) != object_snapshot:
            raise VersionChunkRefConflictError(
                "Object Head changed while reading the Head index"
            )
        if self._index.get_sequence(object_id) != sequence:
            raise VersionChunkRefConflictError(
                "Object Chunk Index changed while reading the Head index"
            )
        return VersionChunkRefResolution(
            object_id=object_id,
            version_id=version.version_id,
            sequence=sequence,
            refs=refs,
            source=ChunkRefResolutionSource.HEAD_INDEX,
        )

    def _validate_chunk_catalog(
        self,
        object_id: str,
        refs: tuple[ChunkRef, ...],
    ) -> None:
        for ref in refs:
            if self._chunks.get(object_id, ref.chunk_id) is None:
                raise VersionChunkRefIntegrityError(
                    f"Chunk {ref.chunk_id!r} is missing from Object catalog"
                )

    @staticmethod
    def _validate_identity(object_id: str, sequence: int) -> None:
        if not isinstance(object_id, str) or not object_id.strip():
            raise ValueError("object_id must be a non-empty string")
        if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 1:
            raise ValueError("sequence must be an integer >= 1")
