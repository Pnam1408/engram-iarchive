from types import SimpleNamespace

from engram.client.infrastructure.prepared_submission import LocalPreparedSubmissionStore
from engram.client.models import PreparedSubmissionStatus
from engram.client.services.prepared_submission_recovery_service import (
    PreparedSubmissionRecoveryService,
)


class FakeRepository:
    def __init__(self, identities, records):
        self.identities = tuple(identities)
        self.records = records

    def list_recovery_identities(self):
        return self.identities

    def get(self, object_id, version_id):
        return self.records.get((object_id, version_id))


def test_recovery_reports_verified_missing_orphan_and_temp(tmp_path):
    store = LocalPreparedSubmissionStore(tmp_path / "payloads")
    root = b"r" * 32
    store.save("object-verified", "version-verified", (), root)
    store.save("object-orphan", "version-orphan", (), root)
    (tmp_path / "payloads" / ".tmp" / "unfinished-write").mkdir()

    identities = (
        ("object-verified", "version-verified"),
        ("object-missing", "version-missing"),
    )
    records = {
        ("object-verified", "version-verified"): SimpleNamespace(
            status=PreparedSubmissionStatus.PREPARED
        )
    }
    service = PreparedSubmissionRecoveryService(
        FakeRepository(identities, records), store
    )

    report = service.recover()

    assert report.verified_version_ids == ("version-verified",)
    assert report.resumable_version_ids == ("version-verified",)
    assert report.missing_payload_version_ids == ("version-missing",)
    assert report.orphaned_bundle_ids == ("object-orphan/version-orphan",)
    assert report.orphaned_temp_directories == ("unfinished-write",)
    assert report.recovered_version_ids == ()


def test_recovery_reports_corrupt_bundle_without_mutating_checkpoint(tmp_path):
    store = LocalPreparedSubmissionStore(tmp_path / "payloads")
    store.save("object-1", "version-1", (), b"r" * 32)
    manifest = (
        tmp_path / "payloads" / store._identifier("object-1", "object_id")
        / store._identifier("version-1", "version_id") / "manifest.json"
    )
    manifest.write_text("not-json", encoding="utf-8")

    repository = FakeRepository(
        (("object-1", "version-1"),),
        {("object-1", "version-1"): SimpleNamespace(status=PreparedSubmissionStatus.ADMITTED)},
    )
    report = PreparedSubmissionRecoveryService(repository, store).recover()

    assert report.corrupted_version_ids == ("version-1",)
    assert report.missing_payload_version_ids == ()
    assert len(report.unreadable_bundle_directories) == 1
    assert repository.records[("object-1", "version-1")].status is PreparedSubmissionStatus.ADMITTED
