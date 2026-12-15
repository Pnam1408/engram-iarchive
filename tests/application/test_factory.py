from __future__ import annotations

import pytest

from engram.application import ApplicationConfig, ApplicationFactory
from engram.metadata.database import MetadataDB
from engram.application.context import ApplicationContext


class Ready:
    def is_ready(self, result) -> bool:
        return True


def test_factory_builds_context_and_context_closes_database(tmp_path):
    context = ApplicationFactory.create(
        ApplicationConfig(metadata_path=tmp_path / "metadata.db"),
        physical_readiness=Ready(),
    )

    assert isinstance(context, ApplicationContext)
    assert context.version_commit is not None
    assert context.is_closed is False

    context.close()
    context.close()
    assert context.is_closed is True

    with pytest.raises(Exception):
        context.db.get("objects", b"missing")


def test_context_manager_closes_database(tmp_path):
    with ApplicationFactory.create(
        ApplicationConfig(metadata_path=tmp_path / "metadata.db"),
        physical_readiness=Ready(),
    ) as context:
        assert context.is_closed is False

    assert context.is_closed is True


def test_factory_requires_readiness_checker():
    with pytest.raises(TypeError, match="physical_readiness"):
        ApplicationFactory.create(
            ApplicationConfig(metadata_path="unused.db"),
            physical_readiness=object(),
        )


def test_factory_closes_database_if_wiring_fails(tmp_path, monkeypatch):
    created = []
    real_db = MetadataDB

    class TrackingDB(real_db):
        def __init__(self, path):
            super().__init__(path)
            created.append(self)

    def fail_commitment_service():
        raise RuntimeError("wiring failed")

    monkeypatch.setattr("engram.application.factory.MetadataDB", TrackingDB)
    monkeypatch.setattr(
        "engram.application.factory.VersionCommitmentService",
        fail_commitment_service,
    )

    with pytest.raises(RuntimeError, match="wiring failed"):
        ApplicationFactory.create(
            ApplicationConfig(metadata_path=tmp_path / "metadata.db"),
            physical_readiness=Ready(),
        )

    assert len(created) == 1
    assert created[0]._closed is True
