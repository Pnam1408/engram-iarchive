from __future__ import annotations

from dataclasses import replace

from engram.application.ports.application_port import ApplicationPort
from engram.client.contracts import (
    ClientChunkIndexRepository,
    ClientStateRepository,
    ClientStateRepositoryConflict,
)
from engram.client.coordination import ClientObjectLockManager
from engram.client.models import ClientReconciliationPlan
from engram.client.services.client_state_recovery_builder import (
    ClientStateRecoveryBuilder,
)


class ClientStateReconciliationError(Exception):
    """Base error for Client state reconciliation failures."""


class ClientStateReconciliationConflict(ClientStateReconciliationError):
    """Local Client state changed while reconciliation was being committed."""


class ClientStateReconciler:
    """Reconcile durable Client state with the authoritative Application snapshot.

    The logical state is committed with CAS before the derived Chunk Index is
    updated. Index operations are replayed on every reconciliation, including
    when the logical state already matches the recovery plan. This makes a
    crash between the state write and index updates recoverable by retry.
    """

    def __init__(
        self,
        *,
        application: ApplicationPort,
        state_repository: ClientStateRepository,
        chunk_index_repository: ClientChunkIndexRepository,
        recovery_builder: ClientStateRecoveryBuilder | None = None,
        lock_manager: ClientObjectLockManager,
    ) -> None:
        if application is None:
            raise TypeError("application is required")
        if not callable(getattr(application, "get_object_recovery_context", None)):
            raise TypeError("application must provide get_object_recovery_context()")
        if not callable(getattr(state_repository, "get", None)):
            raise TypeError("state_repository must provide get()")
        if not callable(getattr(state_repository, "save", None)):
            raise TypeError("state_repository must provide save()")
        if not callable(getattr(state_repository, "replace", None)):
            raise TypeError("state_repository must provide replace()")
        for method in (
            "register_accepted",
            "mark_committed_by_version",
            "invalidate_by_version",
        ):
            if not callable(getattr(chunk_index_repository, method, None)):
                raise TypeError(f"chunk_index_repository must provide {method}()")

        self._application = application
        self._states = state_repository
        self._chunks = chunk_index_repository
        if not isinstance(lock_manager, ClientObjectLockManager):
            raise TypeError("lock_manager must be a ClientObjectLockManager")

        self._builder = recovery_builder or ClientStateRecoveryBuilder()
        self._locks = lock_manager

    @staticmethod
    def _same_logical_state(left, right) -> bool:
        """Compare recovered content without treating repository revision as data."""
        return replace(left, revision=0) == replace(right, revision=0)

    def reconcile(self, object_id: str) -> ClientReconciliationPlan:
        """Rebuild and persist one Object's Client state; safe to retry."""
        if not isinstance(object_id, str) or not object_id:
            raise ValueError("object_id must be a non-empty string")

        with self._locks.lock_for(object_id):
            # Read the authoritative snapshot and validate the complete plan
            # before making any local mutation.
            context = self._application.get_object_recovery_context(object_id)
            if context.committed_context.object_id != object_id:
                raise ClientStateReconciliationError(
                    "Application returned a recovery context for another Object"
                )
            plan = self._builder.build(context)
            if plan.object_state.object_id != object_id:
                raise ClientStateReconciliationError(
                    "Recovery builder returned state for another Object"
                )

            current_state = self._states.get(object_id)
            target_state = plan.object_state

            # Commit the logical snapshot first. A CAS/save conflict must happen
            # before any Chunk Index mutation.
            try:
                if current_state is None:
                    self._states.save(target_state)
                elif self._same_logical_state(current_state, target_state):
                    # Preserve the revision actually persisted in the repository.
                    target_state = replace(
                        target_state,
                        revision=current_state.revision,
                    )
                else:
                    target_state = replace(
                        target_state,
                        revision=current_state.revision + 1,
                    )
                    self._states.replace(
                        target_state,
                        expected_revision=current_state.revision,
                    )
            except ClientStateRepositoryConflict as exc:
                raise ClientStateReconciliationConflict(
                    "Client state changed while reconciliation was being committed"
                ) from exc

            # Always replay Index operations, even if state already matched.
            # A previous run may have persisted state and crashed before finishing
            # these operations. Repository methods must be idempotent.
            for version_id in plan.invalidated_version_ids:
                self._chunks.invalidate_by_version(object_id, version_id)

            # Application currently exposes observation time, not exact commit time.
            for version_id in plan.committed_version_ids:
                self._chunks.mark_committed_by_version(
                    object_id,
                    version_id,
                    plan.observed_at,
                )

            for entry in plan.pending_chunk_entries:
                self._chunks.register_accepted(entry)

            # Return the actual target revision, not the builder's default revision.
            if target_state is not plan.object_state:
                plan = replace(plan, object_state=target_state)
            return plan
