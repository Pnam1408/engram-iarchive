from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from engram.client.contracts.client_state_repository import ClientStateRepositoryConflict
from engram.client.coordination import ClientObjectLockManager
from engram.client.services.client_state_reconciler import (
    ClientStateReconciliationConflict,
    ClientStateReconciliationError,
    ClientStateReconciler,
)


def make_reconciler(*, current_state=None, builder=None):
    calls = []
    state_repo = Mock()
    state_repo.get.side_effect = lambda object_id: current_state
    state_repo.save.side_effect = lambda state: calls.append(("save", state))
    state_repo.replace.side_effect = lambda state, expected_head_version_id: calls.append(
        ("replace", state, expected_head_version_id)
    )

    chunk_repo = Mock()
    chunk_repo.invalidate_by_version.side_effect = lambda *args: calls.append(
        ("invalidate", *args)
    )
    chunk_repo.mark_committed_by_version.side_effect = lambda *args: calls.append(
        ("commit", *args)
    )
    chunk_repo.register_accepted.side_effect = lambda entry: calls.append(
        ("register", entry)
    )

    object_state = SimpleNamespace(object_id="obj-1")
    pending_entry = SimpleNamespace(chunk_id="chunk-1")
    plan = SimpleNamespace(
        object_state=object_state,
        pending_chunk_entries=(pending_entry,),
        committed_version_ids=("v-committed",),
        invalidated_version_ids=("v-failed",),
        observed_at=1234,
    )
    builder = builder or Mock(build=Mock(return_value=plan))
    context = SimpleNamespace(committed_context=SimpleNamespace(object_id="obj-1"))
    app = Mock(get_object_recovery_context=Mock(return_value=context))
    reconciler = ClientStateReconciler(
        application=app,
        state_repository=state_repo,
        chunk_index_repository=chunk_repo,
        recovery_builder=builder,
        lock_manager=ClientObjectLockManager(),
    )
    return reconciler, app, state_repo, chunk_repo, builder, calls, plan


def test_reconcile_applies_index_transitions_then_saves_state_last():
    reconciler, app, state_repo, chunk_repo, builder, calls, plan = make_reconciler()

    result = reconciler.reconcile("obj-1")

    assert result is plan
    app.get_object_recovery_context.assert_called_once_with("obj-1")
    builder.build.assert_called_once()
    assert [call[0] for call in calls] == [
        "invalidate", "commit", "register", "save"
    ]
    assert calls[0] == ("invalidate", "obj-1", "v-failed")
    assert calls[1] == ("commit", "obj-1", "v-committed", 1234)
    assert calls[-1] == ("save", plan.object_state)


def test_reconcile_replaces_existing_state_using_logical_head_cas():
    existing = SimpleNamespace(
        logical_head_version=SimpleNamespace(version_id="v-local-head")
    )
    reconciler, _, state_repo, _, _, calls, plan = make_reconciler(
        current_state=existing
    )

    reconciler.reconcile("obj-1")

    assert calls[-1] == ("replace", plan.object_state, "v-local-head")
    state_repo.save.assert_not_called()


def test_reconcile_skips_state_write_when_state_already_matches_plan():
    plan_state = SimpleNamespace(object_id="obj-1", logical_head_version=None)
    reconciler, _, state_repo, _, _, calls, _ = make_reconciler(
        current_state=plan_state
    )
    # Make the builder return the exact same object as the persisted state.
    reconciler._builder.build.return_value.object_state = plan_state

    reconciler.reconcile("obj-1")

    assert not any(call[0] in ("save", "replace") for call in calls)
    state_repo.save.assert_not_called()
    state_repo.replace.assert_not_called()


def test_reconcile_surfaces_compare_and_swap_conflict():
    existing = SimpleNamespace(
        logical_head_version=SimpleNamespace(version_id="v-local-head")
    )
    reconciler, _, state_repo, _, _, _, _ = make_reconciler(
        current_state=existing
    )
    state_repo.replace.side_effect = ClientStateRepositoryConflict("stale head")

    with pytest.raises(ClientStateReconciliationConflict):
        reconciler.reconcile("obj-1")


def test_builder_failure_happens_before_any_repository_mutation():
    builder = Mock(build=Mock(side_effect=ValueError("invalid snapshot")))
    reconciler, _, state_repo, chunk_repo, _, _, _ = make_reconciler(builder=builder)

    with pytest.raises(ValueError, match="invalid snapshot"):
        reconciler.reconcile("obj-1")

    state_repo.save.assert_not_called()
    state_repo.replace.assert_not_called()
    chunk_repo.invalidate_by_version.assert_not_called()
    chunk_repo.mark_committed_by_version.assert_not_called()
    chunk_repo.register_accepted.assert_not_called()


def test_reconcile_rejects_context_for_another_object_before_writes():
    reconciler, app, state_repo, chunk_repo, _, _, _ = make_reconciler()
    app.get_object_recovery_context.return_value = SimpleNamespace(
        committed_context=SimpleNamespace(object_id="different-object")
    )

    with pytest.raises(ClientStateReconciliationError, match="another Object"):
        reconciler.reconcile("obj-1")

    state_repo.save.assert_not_called()
    chunk_repo.register_accepted.assert_not_called()
