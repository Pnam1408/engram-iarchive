from dataclasses import dataclass, replace
from types import SimpleNamespace

from engram.application.ports.models import (
    EncryptedChunkSubmissionReceipt,
    VersionAdmissionReceipt,
)
from engram.application.services.pending_version_admission import VersionAdmissionStatus
from engram.client.models import (
    PreparedSubmissionStatus,
    SubmissionResumeOutcome,
)
from engram.client.services.submission_coordinator import SubmissionCoordinator


@dataclass
class FakeRecord:
    object_id: str
    version_id: str
    status: PreparedSubmissionStatus
    revision: int
    prepared: object
    updated_at: int = 10
    created_at: int = 10
    receipt: object = None
    rejection_stage: object = None


class FakeRepository:
    def __init__(self, record):
        self.record = record

    def get(self, object_id, version_id):
        if (object_id, version_id) != (self.record.object_id, self.record.version_id):
            return None
        return self.record

    def list_resumable(self, object_id=None):
        if self.record.status not in {
            PreparedSubmissionStatus.PREPARED,
            PreparedSubmissionStatus.ADMITTED,
            PreparedSubmissionStatus.SUBMITTED,
        }:
            return ()
        if object_id is not None and object_id != self.record.object_id:
            return ()
        return (self.record,)

    def transition(self, object_id, version_id, *, expected_status,
                   expected_revision, new_status, updated_at, receipt=None,
                   rejection_stage=None):
        assert self.record.status is expected_status
        assert self.record.revision == expected_revision
        self.record = replace(
            self.record, status=new_status, revision=expected_revision + 1,
            updated_at=updated_at,
            receipt=(self.record.receipt if new_status is PreparedSubmissionStatus.RECONCILED else receipt),
            rejection_stage=rejection_stage,
        )
        return self.record


class FakeRecovery:
    def recover(self):
        return SimpleNamespace(
            verified_version_ids=("v1",),
            resumable_version_ids=("v1",),
        )


class FakeApplication:
    def admit_version(self, candidate):
        return VersionAdmissionReceipt(
            object_id="o1", version_id="v1", sequence=1,
            admitted_at=20, status=VersionAdmissionStatus.ADMITTED,
        )

    def submit_encrypted_chunks(self, submission):
        return EncryptedChunkSubmissionReceipt(
            version_id="v1", submitted_chunk_ids=frozenset({"c1"}),
            accepted_chunk_count=1, ciphertext_verified=True,
            availability_satisfied=True, forwarded_to_generation=True,
        )


class FakeReconciler:
    def reconcile(self, object_id):
        return SimpleNamespace(
            object_state=SimpleNamespace(
                pending_versions=(SimpleNamespace(
                    version=SimpleNamespace(version_id="v1")
                ),),
                committed_head_version=None,
            )
        )


def make_coordinator(initial_status):
    version = SimpleNamespace(
        object_id="o1", version_id="v1", sequence=1, created_at=1
    )
    candidate = SimpleNamespace(version=version)
    submission = SimpleNamespace(chunks=(SimpleNamespace(chunk_id="c1"),))
    prepared = SimpleNamespace(
        candidate=candidate, encrypted_submission=submission
    )
    record = FakeRecord("o1", "v1", initial_status, 0, prepared)
    repository = FakeRepository(record)
    coordinator = SubmissionCoordinator(
        application=FakeApplication(),
        repository=repository,
        recovery_service=FakeRecovery(),
        state_reconciler=FakeReconciler(),
        clock_ms=lambda: 30,
    )
    return coordinator, repository


def test_resume_prepared_runs_all_checkpoints_to_reconciled():
    coordinator, repository = make_coordinator(PreparedSubmissionStatus.PREPARED)

    result = coordinator.resume_version("o1", "v1")

    assert result.outcome is SubmissionResumeOutcome.COMPLETED
    assert result.initial_status is PreparedSubmissionStatus.PREPARED
    assert result.final_status is PreparedSubmissionStatus.RECONCILED
    assert repository.record.revision == 3


def test_resume_admitted_continues_at_ingestion():
    coordinator, repository = make_coordinator(PreparedSubmissionStatus.ADMITTED)

    result = coordinator.resume_version("o1", "v1")

    assert result.outcome is SubmissionResumeOutcome.COMPLETED
    assert repository.record.revision == 2


def test_resume_submitted_only_reconciles():
    coordinator, repository = make_coordinator(PreparedSubmissionStatus.SUBMITTED)
    repository.record = replace(
        repository.record,
        receipt=EncryptedChunkSubmissionReceipt(
            version_id="v1", submitted_chunk_ids=frozenset({"c1"}),
            accepted_chunk_count=1, ciphertext_verified=True,
            availability_satisfied=True, forwarded_to_generation=True,
        ),
    )

    result = coordinator.resume_version("o1", "v1")

    assert result.outcome is SubmissionResumeOutcome.COMPLETED
    assert repository.record.revision == 1
