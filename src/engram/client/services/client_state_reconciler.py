from __future__ import annotations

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
    """Local Client state changed since the reconciliation snapshot was read."""


class ClientStateReconciler:
    """Reconcile durable Client state with the authoritative Application snapshot.

    All repository mutations are idempotent and the ClientObjectState write is
    deliberately last. A crash before that write can be recovered by rerunning
    reconciliation for the same Object.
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

    def reconcile(self, object_id: str) -> ClientReconciliationPlan:
        """Rebuild and persist one Object's Client state; safe to retry."""
        if not isinstance(object_id, str) or not object_id:
            raise ValueError("object_id must be a non-empty string")

        with self._locks.lock_for(object_id):
            # Read all authoritative data and build/validate the complete plan
            # before the first local mutation.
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
            expected_head_id = (
                current_state.logical_head_version.version_id
                if current_state is not None
                and current_state.logical_head_version is not None
                else None
            )

            # Apply terminal transitions before restoring active pending entries.
            # These operations must be idempotent in the repository implementation.
            for version_id in plan.invalidated_version_ids:
                self._chunks.invalidate_by_version(object_id, version_id)

            # The lifecycle API currently exposes observation time, not the exact
            # commit timestamp. Store observed_at as the local first-observed time.
            for version_id in plan.committed_version_ids:
                self._chunks.mark_committed_by_version(
                    object_id,
                    version_id,
                    plan.observed_at,
                )

            for entry in plan.pending_chunk_entries:
                self._chunks.register_accepted(entry)

            # Persist the logical state last. If a previous attempt already wrote
            # the same state, skip an unnecessary repository mutation.
            if current_state is None:
                self._states.save(plan.object_state)
            elif current_state != plan.object_state:
                try:
                    self._states.replace(
                        plan.object_state,
                        expected_head_version_id=expected_head_id,
                    )
                except ClientStateRepositoryConflict as exc:
                    raise ClientStateReconciliationConflict(
                        "Client state changed while reconciliation was being applied"
                    ) from exc

            return plan
