from uuid import uuid4
from unittest.mock import Mock

import pytest

from engram.application.models.pending_version import (
    CiphertextStatus,
    PendingCommitStatus,
    PendingStorageStatus,
)
from engram.application.ports.models import (
    ObjectChunkEntry,
    ObjectUpdateContext,
)
from engram.application.ports.object_pending_state import (
    ObjectPendingState,
    PendingVersionStatusEntry,
)
from engram.application.ports.recovery_context import (
    ObjectRecoveryContext,
    PendingVersionRecoveryEntry,
    RecoverablePendingChunk,
)
from engram.client.coordination import ClientObjectLockManager
from engram.client.infrastructure.repositories import (
    RocksDBClientChunkIndexRepository,
    RocksDBClientStateRepository,
)
from engram.client.models import (
    ClientChunkIndexEntry,
    ClientChunkStatus,
)
from engram.client.services import (
    ClientStateReconciler,
)
from engram.metadata.database import MetadataDB
from engram.metadata.logical.models import (
    Chunk,
    ChunkRef,
    Object,
    Version,
    VersionDelta,
)

OBJECT_ID = "object-recovery-test"

CONTENT_HASH = b"\x11" * 32
PLAINTEXT_SIZE = 4096

CREATED_AT = 10
ACCEPTED_AT = 11
OBSERVED_AT = 100


@pytest.fixture
def client_db(tmp_path):
    db = MetadataDB(tmp_path / "client" / "metadata")

    yield db

    db.close()


@pytest.fixture
def repositories(client_db):
    state_repository = RocksDBClientStateRepository(client_db)
    chunk_repository = RocksDBClientChunkIndexRepository(client_db)

    return state_repository, chunk_repository


def make_version(
    *,
    object_id=OBJECT_ID,
    version_id=None,
    sequence=1,
    parent_version_id=None,
):
    return Version(
        version_id=version_id or str(uuid4()),
        object_id=object_id,
        sequence=sequence,
        parent_version_id=parent_version_id,
        delta_root=b"\x22" * 32,
        previous_version_hash=(None if sequence == 1 else b"\x33" * 32),
        codec="test-codec",
        writer_public_key=b"test-public-key",
        signature=b"test-signature",
        created_at=CREATED_AT,
    )


def make_chunk_ref(*, chunk_id=None):
    return ChunkRef(
        chunk_ref_id=str(uuid4()),
        chunk_id=chunk_id or str(uuid4()),
        order_key="a0",
    )


def make_pending_context():
    version = make_version()
    chunk_ref = make_chunk_ref()

    delta = VersionDelta(
        object_id=OBJECT_ID,
        version_id=version.version_id,
        sequence=version.sequence,
        added_chunks=(chunk_ref,),
        removed_chunk_ref_ids=(),
        created_at=CREATED_AT,
    )

    committed_context = ObjectUpdateContext(
        object=Object(
            object_id=OBJECT_ID,
            created_at=1,
            updated_at=1,
        ),
        head_version=None,
        active_chunks=(),
    )

    lifecycle_entry = PendingVersionStatusEntry(
        version_id=version.version_id,
        sequence=version.sequence,
        parent_version_id=None,
        admitted_at=ACCEPTED_AT,
        ciphertext_status=CiphertextStatus.VERIFIED,
        storage_status=PendingStorageStatus.READY,
        commit_status=PendingCommitStatus.PENDING,
    )

    pending_state = ObjectPendingState(
        object_id=OBJECT_ID,
        committed_head_version_id=None,
        committed_head_sequence=0,
        pending_head_version_id=version.version_id,
        pending_head_sequence=version.sequence,
        pending_versions=(lifecycle_entry,),
        observed_at=OBSERVED_AT,
    )

    recovery_entry = PendingVersionRecoveryEntry(
        version=version,
        delta=delta,
        admitted_at=ACCEPTED_AT,
        ciphertext_status=CiphertextStatus.VERIFIED,
        storage_status=PendingStorageStatus.READY,
        commit_status=PendingCommitStatus.PENDING,
    )

    recoverable_chunk = RecoverablePendingChunk(
        object_id=OBJECT_ID,
        chunk_id=chunk_ref.chunk_id,
        content_hash=CONTENT_HASH,
        plaintext_size=PLAINTEXT_SIZE,
        origin_version_id=version.version_id,
    )

    context = ObjectRecoveryContext(
        committed_context=committed_context,
        pending_state=pending_state,
        pending_versions=(recovery_entry,),
        recoverable_chunks=(recoverable_chunk,),
        observed_at=OBSERVED_AT,
    )

    return context, version, chunk_ref


def make_terminal_context(commit_status, *, version, chunk_ref):
    if commit_status is PendingCommitStatus.COMMITTED:
        chunk = Chunk(
            object_id=OBJECT_ID,
            chunk_id=chunk_ref.chunk_id,
            content_hash=CONTENT_HASH,
            plaintext_size=PLAINTEXT_SIZE,
            created_at=CREATED_AT,
        )

        committed_context = ObjectUpdateContext(
            object=Object(
                object_id=OBJECT_ID,
                head_sequence=version.sequence,
                head_version_id=version.version_id,
                created_at=1,
                updated_at=OBSERVED_AT,
            ),
            head_version=version,
            active_chunks=(
                ObjectChunkEntry(
                    chunk_ref=chunk_ref,
                    chunk=chunk,
                ),
            ),
        )

        committed_head_id = version.version_id
        committed_head_sequence = version.sequence

    else:
        committed_context = ObjectUpdateContext(
            object=Object(
                object_id=OBJECT_ID,
                created_at=1,
                updated_at=1,
            ),
            head_version=None,
            active_chunks=(),
        )

        committed_head_id = None
        committed_head_sequence = 0

    lifecycle_entry = PendingVersionStatusEntry(
        version_id=version.version_id,
        sequence=version.sequence,
        parent_version_id=version.parent_version_id,
        admitted_at=ACCEPTED_AT,
        ciphertext_status=CiphertextStatus.VERIFIED,
        storage_status=PendingStorageStatus.READY,
        commit_status=commit_status,
    )

    pending_state = ObjectPendingState(
        object_id=OBJECT_ID,
        committed_head_version_id=committed_head_id,
        committed_head_sequence=committed_head_sequence,
        pending_head_version_id=None,
        pending_head_sequence=0,
        pending_versions=(lifecycle_entry,),
        observed_at=OBSERVED_AT,
    )

    return ObjectRecoveryContext(
        committed_context=committed_context,
        pending_state=pending_state,
        pending_versions=(),
        recoverable_chunks=(),
        observed_at=OBSERVED_AT,
    )


def make_reconciler(repositories, context):
    state_repository, chunk_repository = repositories

    application = Mock()
    application.get_object_recovery_context.return_value = context

    reconciler = ClientStateReconciler(
        application=application,
        state_repository=state_repository,
        chunk_index_repository=chunk_repository,
        lock_manager=ClientObjectLockManager(),
    )

    return reconciler, application


def make_pending_index_entry(version, chunk_ref):
    return ClientChunkIndexEntry(
        object_id=OBJECT_ID,
        chunk_id=chunk_ref.chunk_id,
        content_hash=CONTENT_HASH,
        plaintext_size=PLAINTEXT_SIZE,
        origin_version_id=version.version_id,
        status=ClientChunkStatus.PENDING,
        created_at=CREATED_AT,
        accepted_at=ACCEPTED_AT,
    )


# ---------------------------------------------------------------------------
# 1. Initial recovery
# ---------------------------------------------------------------------------


def test_recovery_restores_client_state_and_pending_chunk(repositories):
    context, version, chunk_ref = make_pending_context()
    reconciler, application = make_reconciler(repositories, context)

    state_repository, chunk_repository = repositories

    plan = reconciler.reconcile(OBJECT_ID)

    # Application snapshot was requested.
    application.get_object_recovery_context.assert_called_once_with(OBJECT_ID)

    # Client State was reconstructed from the pending Version chain.
    state = state_repository.get(OBJECT_ID)

    assert state is not None
    assert state.object_id == OBJECT_ID
    assert state.revision == 0
    assert state.logical_head_version == version
    assert state.logical_head_chunk_refs == (chunk_ref,)

    # Pending Chunk was restored into the local dedup index.
    entry = chunk_repository.get(
        OBJECT_ID,
        CONTENT_HASH,
        PLAINTEXT_SIZE,
    )

    assert entry is not None
    assert entry.chunk_id == chunk_ref.chunk_id
    assert entry.origin_version_id == version.version_id
    assert entry.status is ClientChunkStatus.PENDING

    assert plan.object_state == state


# ---------------------------------------------------------------------------
# 2. Idempotent recovery
# ---------------------------------------------------------------------------


def test_repeated_recovery_does_not_increment_revision(repositories):
    context, version, chunk_ref = make_pending_context()
    reconciler, _ = make_reconciler(repositories, context)

    state_repository, chunk_repository = repositories

    first_plan = reconciler.reconcile(OBJECT_ID)
    first_state = state_repository.get(OBJECT_ID)

    second_plan = reconciler.reconcile(OBJECT_ID)
    second_state = state_repository.get(OBJECT_ID)

    assert first_state is not None
    assert second_state is not None

    # No logical state change means no revision increment.
    assert second_state.revision == first_state.revision

    assert second_state.logical_head_version.version_id == version.version_id
    assert second_plan.object_state.revision == first_plan.object_state.revision

    # The Chunk remains reusable and has not been duplicated.
    entry = chunk_repository.get(
        OBJECT_ID,
        CONTENT_HASH,
        PLAINTEXT_SIZE,
    )

    assert entry is not None
    assert entry.chunk_id == chunk_ref.chunk_id
    assert entry.status is ClientChunkStatus.PENDING


# ---------------------------------------------------------------------------
# 3. Commit recovery
# ---------------------------------------------------------------------------


def test_recovery_marks_pending_chunks_committed(repositories):
    state_repository, chunk_repository = repositories

    context, version, chunk_ref = make_pending_context()

    # Simulate a previous local state before Application commit is observed.
    chunk_repository.register_accepted(make_pending_index_entry(version, chunk_ref))

    committed_context = make_terminal_context(
        PendingCommitStatus.COMMITTED,
        version=version,
        chunk_ref=chunk_ref,
    )

    reconciler, _ = make_reconciler(
        repositories,
        committed_context,
    )

    reconciler.reconcile(OBJECT_ID)

    state = state_repository.get(OBJECT_ID)

    assert state is not None
    assert state.committed_head_version is not None
    assert state.committed_head_version.version_id == version.version_id
    assert state.pending_versions == ()

    entry = chunk_repository.get(
        OBJECT_ID,
        CONTENT_HASH,
        PLAINTEXT_SIZE,
    )

    assert entry is not None
    assert entry.status is ClientChunkStatus.COMMITTED
    assert entry.committed_at == OBSERVED_AT


# ---------------------------------------------------------------------------
# 4. Failure recovery
# ---------------------------------------------------------------------------


def test_recovery_invalidates_chunks_from_failed_version(repositories):
    state_repository, chunk_repository = repositories

    context, version, chunk_ref = make_pending_context()

    chunk_repository.register_accepted(make_pending_index_entry(version, chunk_ref))

    failed_context = make_terminal_context(
        PendingCommitStatus.FAILED,
        version=version,
        chunk_ref=chunk_ref,
    )

    reconciler, _ = make_reconciler(
        repositories,
        failed_context,
    )

    reconciler.reconcile(OBJECT_ID)

    state = state_repository.get(OBJECT_ID)

    assert state is not None
    assert state.logical_head_version is None
    assert state.pending_versions == ()

    # Primary record is retained for historical inspection.
    historical_entry = chunk_repository.get_by_chunk_id(
        OBJECT_ID,
        chunk_ref.chunk_id,
    )

    assert historical_entry is not None
    assert historical_entry.status is ClientChunkStatus.INVALID

    # INVALID entries are no longer reusable.
    reusable_entry = chunk_repository.get(
        OBJECT_ID,
        CONTENT_HASH,
        PLAINTEXT_SIZE,
    )

    assert reusable_entry is None


# ---------------------------------------------------------------------------
# 5. Recovery after partial failure
# ---------------------------------------------------------------------------


def test_recovery_retry_repairs_chunk_index_after_partial_failure(
    repositories,
    monkeypatch,
):
    context, version, chunk_ref = make_pending_context()

    reconciler, _ = make_reconciler(repositories, context)

    state_repository, chunk_repository = repositories

    original_register = chunk_repository.register_accepted
    calls = 0

    def fail_once(entry):
        nonlocal calls
        calls += 1

        if calls == 1:
            raise RuntimeError("simulated failure during Chunk Index update")

        return original_register(entry)

    monkeypatch.setattr(
        chunk_repository,
        "register_accepted",
        fail_once,
    )

    # First attempt persists Client State but fails before registering Chunk.
    with pytest.raises(
        RuntimeError,
        match="simulated failure",
    ):
        reconciler.reconcile(OBJECT_ID)

    state_after_failure = state_repository.get(OBJECT_ID)

    assert state_after_failure is not None
    assert state_after_failure.revision == 0

    # Chunk Index has not been repaired yet.
    assert (
        chunk_repository.get(
            OBJECT_ID,
            CONTENT_HASH,
            PLAINTEXT_SIZE,
        )
        is None
    )

    # Retry: state already matches, but Index operations must still replay.
    reconciler.reconcile(OBJECT_ID)

    repaired_state = state_repository.get(OBJECT_ID)

    assert repaired_state is not None
    assert repaired_state.revision == 0

    repaired_entry = chunk_repository.get(
        OBJECT_ID,
        CONTENT_HASH,
        PLAINTEXT_SIZE,
    )

    assert repaired_entry is not None
    assert repaired_entry.chunk_id == chunk_ref.chunk_id
    assert repaired_entry.origin_version_id == version.version_id
    assert repaired_entry.status is ClientChunkStatus.PENDING

    assert calls == 2
