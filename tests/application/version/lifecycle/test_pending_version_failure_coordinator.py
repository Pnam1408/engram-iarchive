from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest

from engram.application.models import (
    CiphertextStatus,
    PendingCommitStatus,
    PendingStorageStatus,
    ObjectPendingHead,
)
from engram.application.version.lifecycle import (
    PendingVersionFailureCoordinator,
    PendingVersionFailureIntegrityError,
    PendingVersionFailureReason,
)


class FakeBatch:
    def __init__(self):
        self.committed = False

    def commit(self):
        self.committed = True


class FakeDB:
    def __init__(self):
        self.batch_instance = FakeBatch()

    @contextmanager
    def batch(self):
        yield self.batch_instance


class FakeLock:
    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


class FakeLocks:
    def lock_for(self, _object_id):
        return FakeLock()


class FakePendingVersions:
    def __init__(self, records):
        self.records = {(r.version.object_id, r.version.sequence): r for r in records}
        self.updates = []

    def get(self, object_id, sequence):
        return self.records.get((object_id, sequence))

    def list_for_object(self, object_id, *, start_sequence=1, limit=None):
        values = tuple(
            self.records[key]
            for key in sorted(self.records)
            if key[0] == object_id and key[1] >= start_sequence
        )
        return values if limit is None else values[:limit]

    def update_status(self, object_id, sequence, **kwargs):
        self.updates.append((object_id, sequence, kwargs))


class FakeHeads:
    def __init__(self, head):
        self.head = head
        self.deleted = None
        self.rewound = None

    def get(self, _object_id):
        return self.head

    def delete(self, object_id, *, expected_head, batch):
        assert self.head == expected_head
        self.deleted = (object_id, expected_head, batch)
        self.head = None

    def stage_rewind(self, head, *, expected_head, batch):
        assert self.head == expected_head
        self.rewound = (head, expected_head, batch)
        self.head = head


class FakeRegistry:
    def __init__(self):
        self.removed = []

    def stage_unregister_submission(self, object_id, version_id, batch):
        self.removed.append((object_id, version_id, batch))
        return 0


def pending(
    sequence,
    *,
    object_id="object-1",
    ciphertext=CiphertextStatus.VERIFIED,
    storage=PendingStorageStatus.IN_PROGRESS,
    commit=PendingCommitStatus.PENDING,
):
    return SimpleNamespace(
        version=SimpleNamespace(
            object_id=object_id,
            sequence=sequence,
            version_id=str(uuid4()),
        ),
        ciphertext_status=ciphertext,
        storage_status=storage,
        commit_status=commit,
    )


def build(records, *, committed_head=0):
    object_id = "object-1"
    head_record = max(records, key=lambda item: item.version.sequence)
    head = ObjectPendingHead(
        object_id=object_id,
        pending_version_id=head_record.version.version_id,
        sequence=head_record.version.sequence,
    )
    db = FakeDB()
    pending_repo = FakePendingVersions(records)
    head_repo = FakeHeads(head)
    registry = FakeRegistry()
    coordinator = PendingVersionFailureCoordinator(
        db,
        objects=SimpleNamespace(get=lambda _object_id: SimpleNamespace(head_sequence=committed_head)),
        pending_versions=pending_repo,
        pending_heads=head_repo,
        lock_manager=FakeLocks(),
        pending_chunk_registry=registry,
    )
    return coordinator, db, pending_repo, head_repo, registry


def test_invalid_ciphertext_fails_target_cancels_descendants_and_rewinds_head():
    first = pending(
        1,
        ciphertext=CiphertextStatus.INVALID,
        storage=PendingStorageStatus.NOT_STARTED,
    )
    second = pending(2)
    third = pending(3)
    coordinator, db, pending_repo, heads, registry = build([first, second, third])

    result = coordinator.fail_invalid_ciphertext("object-1", 1)

    assert result.failed_version_id == first.version.version_id
    assert result.reason is PendingVersionFailureReason.INVALID_CIPHERTEXT
    assert result.cancelled_version_ids == (
        second.version.version_id,
        third.version.version_id,
    )
    assert result.rewound_head_sequence == 0
    assert heads.deleted is not None
    assert db.batch_instance.committed is True
    assert [item[1] for item in pending_repo.updates] == [1, 2, 3]
    assert [item[1] for item in registry.removed] == [
        first.version.version_id,
        second.version.version_id,
        third.version.version_id,
    ]


def test_unrecoverable_storage_rewinds_to_previous_pending_version():
    first = pending(1)
    failed = pending(
        2,
        storage=PendingStorageStatus.IN_PROGRESS,
    )
    descendant = pending(3)
    coordinator, db, pending_repo, heads, _registry = build(
        [first, failed, descendant]
    )

    result = coordinator.mark_unrecoverable_storage("object-1", 2)

    assert result.reason is PendingVersionFailureReason.UNRECOVERABLE_STORAGE
    assert result.rewound_head_version_id == first.version.version_id
    assert result.rewound_head_sequence == 1
    assert heads.rewound[0].pending_version_id == first.version.version_id
    assert db.batch_instance.committed is True
    assert [item[1] for item in pending_repo.updates] == [2, 3]


def test_reconcile_invalid_ciphertext_resumes_interrupted_failure_handling():
    failed = pending(
        1,
        ciphertext=CiphertextStatus.INVALID,
        storage=PendingStorageStatus.NOT_STARTED,
    )
    coordinator, db, pending_repo, heads, _registry = build([failed])

    result = coordinator.reconcile_invalid_ciphertext("object-1", 1)

    assert result.failed_version_id == failed.version.version_id
    assert db.batch_instance.committed is True
    assert heads.deleted is not None
    assert pending_repo.updates[0][2]["commit_status"] is PendingCommitStatus.FAILED


def test_reconcile_invalid_ciphertext_is_noop_before_verification():
    candidate = pending(
        1,
        ciphertext=CiphertextStatus.NOT_RECEIVED,
        storage=PendingStorageStatus.NOT_STARTED,
    )
    coordinator, db, pending_repo, _heads, _registry = build([candidate])

    result = coordinator.reconcile_invalid_ciphertext("object-1", 1)

    assert result is None
    assert db.batch_instance.committed is False
    assert pending_repo.updates == []


def test_invalid_ciphertext_failure_rejects_non_invalid_target():
    candidate = pending(1)
    coordinator, _db, _repo, _heads, _registry = build([candidate])

    with pytest.raises(PendingVersionFailureIntegrityError):
        coordinator.fail_invalid_ciphertext("object-1", 1)


def test_unrecoverable_storage_requires_verified_ciphertext():
    candidate = pending(
        1,
        ciphertext=CiphertextStatus.RECEIVING,
        storage=PendingStorageStatus.NOT_STARTED,
    )
    coordinator, _db, _repo, _heads, _registry = build([candidate])

    with pytest.raises(PendingVersionFailureIntegrityError):
        coordinator.mark_unrecoverable_storage("object-1", 1)


def test_failure_rejects_committed_descendant():
    failed = pending(
        1,
        ciphertext=CiphertextStatus.INVALID,
        storage=PendingStorageStatus.NOT_STARTED,
    )
    committed_descendant = pending(2, commit=PendingCommitStatus.COMMITTED)
    coordinator, _db, _repo, _heads, _registry = build(
        [failed, committed_descendant]
    )

    with pytest.raises(PendingVersionFailureIntegrityError):
        coordinator.fail_invalid_ciphertext("object-1", 1)


def test_failure_is_idempotent_after_terminalization():
    failed = pending(
        1,
        ciphertext=CiphertextStatus.INVALID,
        storage=PendingStorageStatus.NOT_STARTED,
        commit=PendingCommitStatus.FAILED,
    )
    coordinator, _db, _repo, heads, _registry = build([failed])
    # The prior failure already rewound/deleted the Pending Head.
    heads.head = None

    result = coordinator.fail_invalid_ciphertext("object-1", 1)

    assert result.failed_version_id == failed.version.version_id
    assert result.rewound_head_sequence == 0
