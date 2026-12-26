from __future__ import annotations

from types import SimpleNamespace

import pytest
from uuid import uuid4


from engram.application.generation.coordinator import CoordinatorState
from engram.application.generation.lifecycle import GenerationLifecycleResult
from engram.application.generation.seal_policy_models import GenerationSealReason
from engram.contract import StorageSubmission
from engram.application.orchestration import (
    ApplicationOrchestrator,
    ApplicationOrchestratorError,
)
from engram.application.ports import EncryptedChunkSubmission
from engram.application.services.encrypted_chunk_ingestion import (
    EncryptedChunkIngestionResult,
)
from engram.metadata.logical.models import VersionDelta, ChunkRef
from engram.metadata.logical.services import OrderKeyService
from engram.metadata.physical.models import GenerationStatus
from engram.processing.artifacts import EncryptedChunk


class FakeLifecycle:
    def __init__(self, *, evaluate=None, flush=None):
        self.evaluate_result = evaluate or GenerationLifecycleResult(None, False)
        self.flush_result = flush or GenerationLifecycleResult(None, False)
        self.evaluate_calls = 0
        self.flush_calls = 0

    def evaluate_active_generation(self):
        self.evaluate_calls += 1
        return self.evaluate_result

    def seal_active_generation(self):
        self.flush_calls += 1
        return self.flush_result


class FakeGenerationCoordinator:
    def __init__(self, state=CoordinatorState.ACTIVE, pending_id=None):
        self.state = state
        self.seal_pending_generation_id = pending_id
        self.active_generation_id = (
            "open-generation" if state is CoordinatorState.ACTIVE else None
        )


class FakeIngestion:
    def __init__(self, result):
        self.result = result

    def ingest(self, **kwargs):
        return self.result


class FakeWorkflow:
    def __init__(self, status=GenerationStatus.DEGRADED):
        self.status = status
        self.calls = []

    def run(self, generation_id):
        self.calls.append(generation_id)
        return SimpleNamespace(
            generation_id=generation_id,
            generation_status=self.status,
        )


class FakePendingStorage:
    def __init__(self, affected=()):
        self.affected = tuple(affected)
        self.generation_calls = []
        self.object_calls = []

    def on_generation_processed(self, generation_id):
        self.generation_calls.append(generation_id)
        return SimpleNamespace(affected_object_ids=self.affected)

    def reconcile_object(self, object_id):
        self.object_calls.append(object_id)
        return SimpleNamespace(affected_object_ids=(object_id,))


class FakePendingCommit:
    def __init__(self):
        self.calls = []

    def commit_ready_prefix(self, object_id):
        self.calls.append(object_id)
        return SimpleNamespace(object_id=object_id)


def make_orchestrator(
    *, ingestion_result=None, lifecycle=None, state=None, workflow=None
):
    lifecycle = lifecycle or FakeLifecycle()
    generation = state or FakeGenerationCoordinator()
    workflow = workflow or FakeWorkflow()
    storage = FakePendingStorage(affected=("object-a", "object-b"))
    commit = FakePendingCommit()
    orchestrator = ApplicationOrchestrator(
        version_admission=object(),
        encrypted_chunk_ingestion=FakeIngestion(ingestion_result),
        generation_coordinator=generation,
        generation_lifecycle=lifecycle,
        generation_workflow=workflow,
        pending_version_storage=storage,
        pending_version_commit=commit,
    )
    return orchestrator, lifecycle, generation, workflow, storage, commit


def make_submission(*, with_chunk: bool) -> EncryptedChunkSubmission:
    version_id = str(uuid4())
    chunk_id = str(uuid4())
    add_chunks = ()
    if with_chunk:
        add_chunks = (
            ChunkRef(
                chunk_ref_id=str(uuid4()),
                chunk_id=chunk_id,
                order_key=OrderKeyService().generate_between(None, None),
            ),
        )
    delta = VersionDelta(
        object_id="object-a",
        version_id=version_id,
        sequence=1,
        added_chunks=add_chunks,
        removed_chunk_ref_ids=(),
        created_at=1,
    )
    storage_submission = StorageSubmission(
        version_id=version_id,
        encrypted_chunk_root=b"r" * 32,
        signature=b"s" * 64,
    )
    chunks = ()
    if with_chunk:
        chunks = (
            EncryptedChunk(
                object_id="object-a",
                chunk_id=chunk_id,
                algorithm="AES-256-GCM",
                key_id="key-a",
                nonce=b"n" * 12,
                ciphertext=b"ciphertext",
                plaintext_size=10,
                plaintext_sha256="a" * 64,
            ),
        )
    return EncryptedChunkSubmission(delta, storage_submission, chunks)


def ingestion_result(*, forwarded: bool) -> EncryptedChunkIngestionResult:
    return EncryptedChunkIngestionResult(
        version_id=str(uuid4()),
        submitted_chunk_ids=frozenset({"chunk-a"}) if forwarded else frozenset(),
        accepted_chunk_count=1 if forwarded else 0,
        ciphertext_verified=True,
        availability_satisfied=True,
        forwarded_to_generation=forwarded,
    )


def test_submit_evaluates_policy_after_chunks_are_forwarded():
    lifecycle = FakeLifecycle()
    orchestrator, _, _, _, storage, _ = make_orchestrator(
        ingestion_result=ingestion_result(forwarded=True), lifecycle=lifecycle
    )

    result = orchestrator.submit_encrypted_chunks(make_submission(with_chunk=True))

    assert lifecycle.evaluate_calls == 1
    assert result.lifecycle is not None
    assert result.generation_processing is None
    assert result.reconciliation is None
    assert storage.object_calls == []


def test_submit_processes_generation_when_policy_seals_it():
    lifecycle = FakeLifecycle(
        evaluate=GenerationLifecycleResult(
            "generation-sealed", True, GenerationSealReason.MAX_PAYLOAD_BYTES
        )
    )
    workflow = FakeWorkflow(status=GenerationStatus.DEGRADED)
    orchestrator, _, _, workflow, storage, _ = make_orchestrator(
        ingestion_result=ingestion_result(forwarded=True),
        lifecycle=lifecycle,
        workflow=workflow,
    )

    result = orchestrator.submit_encrypted_chunks(make_submission(with_chunk=True))

    assert workflow.calls == ["generation-sealed"]
    assert result.generation_processing is not None
    assert result.generation_processing.storage is None
    assert storage.generation_calls == []


def test_reuse_only_submission_reconciles_object_without_seal_evaluation():
    lifecycle = FakeLifecycle()
    orchestrator, _, _, _, storage, commit = make_orchestrator(
        ingestion_result=ingestion_result(forwarded=False), lifecycle=lifecycle
    )

    result = orchestrator.submit_encrypted_chunks(make_submission(with_chunk=False))

    assert lifecycle.evaluate_calls == 0
    assert result.lifecycle is None
    assert result.generation_processing is None
    assert result.reconciliation is not None
    assert storage.object_calls == ["object-a"]
    assert commit.calls == ["object-a"]


def test_flush_generation_seals_and_processes_even_without_policy_threshold():
    lifecycle = FakeLifecycle(
        flush=GenerationLifecycleResult(
            "generation-manual", True, GenerationSealReason.MANUAL
        )
    )
    workflow = FakeWorkflow(status=GenerationStatus.DEGRADED)
    orchestrator, _, _, workflow, _, _ = make_orchestrator(
        lifecycle=lifecycle, workflow=workflow
    )

    result = orchestrator.flush_generation()

    assert lifecycle.flush_calls == 1
    assert workflow.calls == ["generation-manual"]
    assert result is not None


def test_flush_returns_none_when_there_is_no_nonempty_generation():
    orchestrator, lifecycle, _, workflow, _, _ = make_orchestrator()

    result = orchestrator.flush_generation()

    assert result is None
    assert lifecycle.flush_calls == 1
    assert workflow.calls == []


def test_process_active_generation_does_not_implicitly_flush_open_generation():
    orchestrator, _, generation, workflow, _, _ = make_orchestrator(
        state=FakeGenerationCoordinator(state=CoordinatorState.ACTIVE)
    )

    result = orchestrator.process_active_generation()

    assert result is None
    assert workflow.calls == []
    assert generation.active_generation_id == "open-generation"


def test_process_active_generation_resumes_only_seal_pending_generation():
    orchestrator, _, _, workflow, _, _ = make_orchestrator(
        state=FakeGenerationCoordinator(
            state=CoordinatorState.SEAL_PENDING,
            pending_id="generation-pending",
        )
    )

    result = orchestrator.process_active_generation()

    assert result is not None
    assert workflow.calls == ["generation-pending"]


def test_policy_evaluation_entrypoint_processes_only_when_sealed():
    lifecycle = FakeLifecycle(
        evaluate=GenerationLifecycleResult(
            "generation-by-policy", True, GenerationSealReason.MAX_RECORD_COUNT
        )
    )
    workflow = FakeWorkflow(status=GenerationStatus.DEGRADED)
    orchestrator, _, _, workflow, _, _ = make_orchestrator(
        lifecycle=lifecycle, workflow=workflow
    )

    result = orchestrator.evaluate_generation_lifecycle()

    assert result is not None
    assert workflow.calls == ["generation-by-policy"]


def test_available_generation_reconciles_and_commits_every_affected_object():
    lifecycle = FakeLifecycle(
        evaluate=GenerationLifecycleResult(
            "generation-available", True, GenerationSealReason.MAX_PAYLOAD_BYTES
        )
    )
    workflow = FakeWorkflow(status=GenerationStatus.AVAILABLE)
    orchestrator, _, _, workflow, storage, commit = make_orchestrator(
        lifecycle=lifecycle, workflow=workflow
    )

    result = orchestrator.evaluate_generation_lifecycle()

    assert result is not None
    assert result.storage is not None
    assert storage.generation_calls == ["generation-available"]
    assert commit.calls == ["object-a", "object-b"]
    assert tuple(item.object_id for item in result.commits) == (
        "object-a",
        "object-b",
    )


def test_process_generation_rejects_current_open_generation():
    orchestrator, _, _, workflow, _, _ = make_orchestrator(
        state=FakeGenerationCoordinator(state=CoordinatorState.ACTIVE)
    )

    with pytest.raises(ApplicationOrchestratorError):
        orchestrator.process_generation("open-generation")

    assert workflow.calls == []
