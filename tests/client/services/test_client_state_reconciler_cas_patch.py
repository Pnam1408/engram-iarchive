from dataclasses import dataclass
from types import SimpleNamespace
import unittest

from engram.client.contracts import ClientStateRepositoryConflict
from engram.client.coordination import ClientObjectLockManager
from engram.client.services.client_state_reconciler import (
    ClientStateReconciler,
    ClientStateReconciliationConflict,
)


@dataclass(frozen=True)
class FakeState:
    object_id: str
    logical_value: str
    revision: int = 0


@dataclass(frozen=True)
class FakePlan:
    object_state: FakeState
    pending_chunk_entries: tuple = ()
    committed_version_ids: tuple = ()
    invalidated_version_ids: tuple = ()
    observed_at: int = 100


class FakeStateRepository:
    def __init__(self, state=None, conflict_on_save=False, conflict_on_replace=False):
        self.state = state
        self.conflict_on_save = conflict_on_save
        self.conflict_on_replace = conflict_on_replace
        self.events = []

    def get(self, object_id):
        self.events.append("get")
        return self.state

    def save(self, state):
        self.events.append("save")
        if self.conflict_on_save or self.state is not None:
            raise ClientStateRepositoryConflict()
        self.state = state

    def replace(self, state, expected_revision):
        self.events.append(("replace", expected_revision))
        if self.conflict_on_replace or self.state is None:
            raise ClientStateRepositoryConflict()
        if self.state.revision != expected_revision:
            raise ClientStateRepositoryConflict()
        self.state = state


class FakeChunkIndex:
    def __init__(self, events):
        self.events = events

    def invalidate_by_version(self, object_id, version_id):
        self.events.append(("invalidate", version_id))

    def mark_committed_by_version(self, object_id, version_id, committed_at):
        self.events.append(("commit", version_id, committed_at))

    def register_accepted(self, entry):
        self.events.append(("register", entry))


class FakeBuilder:
    def __init__(self, plan):
        self.plan = plan

    def build(self, context):
        return self.plan


class ReconcilerTests(unittest.TestCase):
    def make_reconciler(self, state_repo, plan, events):
        app = SimpleNamespace(
            get_object_recovery_context=lambda object_id: SimpleNamespace(
                committed_context=SimpleNamespace(object_id=object_id)
            )
        )
        index = FakeChunkIndex(events)
        return ClientStateReconciler(
            application=app,
            state_repository=state_repo,
            chunk_index_repository=index,
            recovery_builder=FakeBuilder(plan),
            lock_manager=ClientObjectLockManager(),
        )

    def test_state_cas_happens_before_index_mutations(self):
        events = []
        state_repo = FakeStateRepository(FakeState("obj", "old", revision=4))
        state_repo.events = events
        plan = FakePlan(
            FakeState("obj", "new"),
            committed_version_ids=("v1",),
        )
        reconciler = self.make_reconciler(state_repo, plan, events)

        result = reconciler.reconcile("obj")

        self.assertEqual(result.object_state.revision, 5)
        self.assertEqual(events[1], ("replace", 4))
        self.assertEqual(events[2], ("commit", "v1", 100))

    def test_cas_conflict_prevents_index_mutations(self):
        events = []
        state_repo = FakeStateRepository(
            FakeState("obj", "old", revision=4),
            conflict_on_replace=True,
        )
        state_repo.events = events
        plan = FakePlan(
            FakeState("obj", "new"),
            invalidated_version_ids=("v1",),
        )
        reconciler = self.make_reconciler(state_repo, plan, events)

        with self.assertRaises(ClientStateReconciliationConflict):
            reconciler.reconcile("obj")

        self.assertEqual(events, ["get", ("replace", 4)])

    def test_save_conflict_is_normalized_before_index_mutations(self):
        events = []
        state_repo = FakeStateRepository(conflict_on_save=True)
        state_repo.events = events
        plan = FakePlan(
            FakeState("obj", "new"),
            invalidated_version_ids=("v1",),
        )
        reconciler = self.make_reconciler(state_repo, plan, events)

        with self.assertRaises(ClientStateReconciliationConflict):
            reconciler.reconcile("obj")

        self.assertEqual(events, ["get", "save"])

    def test_matching_state_still_replays_index_operations(self):
        events = []
        state_repo = FakeStateRepository(FakeState("obj", "same", revision=7))
        state_repo.events = events
        plan = FakePlan(
            FakeState("obj", "same", revision=0),
            invalidated_version_ids=("v1",),
            committed_version_ids=("v2",),
        )
        reconciler = self.make_reconciler(state_repo, plan, events)

        result = reconciler.reconcile("obj")

        self.assertEqual(result.object_state.revision, 7)
        self.assertEqual(
            events,
            ["get", ("invalidate", "v1"), ("commit", "v2", 100)],
        )


if __name__ == "__main__":
    unittest.main()
