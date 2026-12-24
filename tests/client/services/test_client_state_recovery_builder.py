import unittest
from dataclasses import replace
from uuid import uuid4

from engram.application.models.pending_version import (
    CiphertextStatus,
    PendingCommitStatus,
    PendingStorageStatus,
)
from engram.application.ports.models import ObjectChunkEntry, ObjectUpdateContext
from engram.application.ports.object_pending_state import (
    ObjectPendingState,
    PendingVersionStatusEntry,
)
from engram.application.ports.recovery_context import (
    ObjectRecoveryContext,
    PendingVersionRecoveryEntry,
    RecoverablePendingChunk,
)
from engram.client.models import ClientChunkStatus
from engram.client.services import (
    ClientStateRecoveryBuilder,
    PendingChunkRecoveryError,
    PendingVersionChainRecoveryError,
)
from engram.metadata.logical.models import (
    Chunk,
    ChunkRef,
    Object,
    Version,
    VersionDelta,
)
from engram.metadata.logical.services import OrderKeyService


def uid() -> str:
    return str(uuid4())


def make_version(
    object_id: str, sequence: int, parent_id: str | None, created_at: int
) -> Version:
    return Version(
        version_id=uid(),
        object_id=object_id,
        sequence=sequence,
        parent_version_id=parent_id,
        delta_root=b"d" * 32,
        previous_version_hash=None if sequence == 1 else b"p" * 32,
        codec="test",
        writer_public_key=b"public-key",
        signature=b"signature",
        created_at=created_at,
    )


def make_ref(chunk_id: str, order_key: str) -> ChunkRef:
    return ChunkRef(chunk_ref_id=uid(), chunk_id=chunk_id, order_key=order_key)


def make_context(
    *,
    wrong_v3_parent: bool = False,
    conflicting_dedup: bool = False,
    conflict_with_committed: bool = False,
) -> ObjectRecoveryContext:
    object_id = "object-1"
    committed_version = make_version(object_id, 1, None, 10)
    v2 = make_version(object_id, 2, committed_version.version_id, 20)
    v3_parent = uid() if wrong_v3_parent else v2.version_id
    v3 = make_version(object_id, 3, v3_parent, 30)

    committed_chunk_id = uid()
    v2_chunk_id = uid()
    v3_chunk_id = uid()

    key_service = OrderKeyService()
    committed_order_key = key_service.generate_between(None, None)
    v2_order_key = key_service.generate_between(committed_order_key, None)
    v3_order_key = key_service.generate_between(v2_order_key, None)

    committed_ref = make_ref(committed_chunk_id, committed_order_key)
    v2_ref = make_ref(v2_chunk_id, v2_order_key)
    v3_ref = make_ref(v3_chunk_id, v3_order_key)

    committed_chunk = Chunk(
        object_id=object_id,
        chunk_id=committed_chunk_id,
        content_hash=b"a" * 32,
        plaintext_size=100,
        created_at=5,
    )
    committed_context = ObjectUpdateContext(
        object=Object(
            object_id=object_id,
            head_sequence=1,
            head_version_id=committed_version.version_id,
            created_at=1,
            updated_at=10,
        ),
        head_version=committed_version,
        active_chunks=(ObjectChunkEntry(committed_ref, committed_chunk),),
    )

    delta2 = VersionDelta(
        object_id=object_id,
        version_id=v2.version_id,
        sequence=2,
        added_chunks=(v2_ref,),
        removed_chunk_ref_ids=(),
        created_at=20,
    )
    delta3 = VersionDelta(
        object_id=object_id,
        version_id=v3.version_id,
        sequence=3,
        added_chunks=(v3_ref,),
        removed_chunk_ref_ids=(v2_ref.chunk_ref_id,),
        created_at=30,
    )

    statuses = (
        PendingVersionStatusEntry(
            v2.version_id,
            2,
            committed_version.version_id,
            21,
            CiphertextStatus.VERIFIED,
            PendingStorageStatus.READY,
            PendingCommitStatus.PENDING,
        ),
        PendingVersionStatusEntry(
            v3.version_id,
            3,
            v3_parent,
            31,
            CiphertextStatus.NOT_RECEIVED,
            PendingStorageStatus.NOT_STARTED,
            PendingCommitStatus.PENDING,
        ),
    )
    pending_state = ObjectPendingState(
        object_id=object_id,
        committed_head_version_id=committed_version.version_id,
        committed_head_sequence=1,
        pending_head_version_id=v3.version_id,
        pending_head_sequence=3,
        pending_versions=statuses,
        observed_at=100,
    )
    recoverable = (
        RecoverablePendingChunk(
            object_id,
            v2_chunk_id,
            (b"a" * 32 if conflict_with_committed else b"b" * 32),
            (100 if conflict_with_committed else 200),
            v2.version_id,
        ),
        RecoverablePendingChunk(
            object_id,
            v3_chunk_id,
            (b"b" * 32 if conflicting_dedup else b"c" * 32),
            200 if conflicting_dedup else 300,
            v3.version_id,
        ),
    )
    return ObjectRecoveryContext(
        committed_context=committed_context,
        pending_state=pending_state,
        pending_versions=(
            PendingVersionRecoveryEntry(
                v2,
                delta2,
                21,
                CiphertextStatus.VERIFIED,
                PendingStorageStatus.READY,
                PendingCommitStatus.PENDING,
            ),
            PendingVersionRecoveryEntry(
                v3,
                delta3,
                31,
                CiphertextStatus.NOT_RECEIVED,
                PendingStorageStatus.NOT_STARTED,
                PendingCommitStatus.PENDING,
            ),
        ),
        recoverable_chunks=recoverable,
        observed_at=100,
    )


class ClientStateRecoveryBuilderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.builder = ClientStateRecoveryBuilder()

    def test_replays_ordered_pending_chain_and_restores_all_pending_chunks(
        self,
    ) -> None:
        plan = self.builder.build(make_context())

        self.assertEqual(plan.object_state.logical_head_sequence, 3)
        self.assertEqual(len(plan.object_state.pending_versions), 2)
        self.assertEqual(len(plan.object_state.logical_head_chunk_refs), 2)
        self.assertEqual(
            {entry.chunk_id for entry in plan.pending_chunk_entries},
            {
                plan.object_state.pending_versions[0].resulting_chunk_refs[-1].chunk_id,
                plan.object_state.pending_versions[1].resulting_chunk_refs[-1].chunk_id,
            },
        )
        self.assertTrue(
            all(
                entry.status is ClientChunkStatus.PENDING
                for entry in plan.pending_chunk_entries
            )
        )

    def test_rejects_pending_version_with_wrong_parent(self) -> None:
        with self.assertRaises(PendingVersionChainRecoveryError):
            self.builder.build(make_context(wrong_v3_parent=True))

    def test_rejects_conflicting_object_scoped_dedup_key(self) -> None:
        with self.assertRaises(PendingChunkRecoveryError):
            self.builder.build(make_context(conflicting_dedup=True))

    def test_rejects_pending_chunk_conflicting_with_committed_dedup_key(self) -> None:
        with self.assertRaises(PendingChunkRecoveryError):
            self.builder.build(make_context(conflict_with_committed=True))

    def test_rejects_chunk_with_non_active_origin_version(self) -> None:
        context = make_context()
        invalid_chunk = replace(
            context.recoverable_chunks[0],
            origin_version_id=uid(),
        )
        context = replace(
            context,
            recoverable_chunks=(invalid_chunk, *context.recoverable_chunks[1:]),
        )
        with self.assertRaises(PendingChunkRecoveryError):
            self.builder.build(context)


if __name__ == "__main__":
    unittest.main()
