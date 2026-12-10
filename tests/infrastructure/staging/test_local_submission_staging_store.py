from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from engram.infrastructure.staging import LocalSubmissionStagingStore


@pytest.fixture
def store(tmp_path: Path) -> LocalSubmissionStagingStore:
    return LocalSubmissionStagingStore(tmp_path / "submission-staging")


@pytest.fixture
def identifiers() -> tuple[str, str]:
    return str(uuid.uuid4()), str(uuid.uuid4())


# ----------------------------------------------------------------------
# Initialization
# ----------------------------------------------------------------------


def test_initialization_creates_storage_directories(
    tmp_path: Path,
) -> None:
    root = tmp_path / "submission-staging"

    LocalSubmissionStagingStore(root)

    assert root.is_dir()
    assert (root / ".tmp").is_dir()


def test_initialization_accepts_existing_directory(
    tmp_path: Path,
) -> None:
    root = tmp_path / "submission-staging"
    root.mkdir()

    store = LocalSubmissionStagingStore(root)

    assert store is not None
    assert (root / ".tmp").is_dir()


# ----------------------------------------------------------------------
# Temporary staging
# ----------------------------------------------------------------------


def test_create_temporary_creates_staging_area(
    store: LocalSubmissionStagingStore,
    identifiers: tuple[str, str],
) -> None:
    object_id, version_id = identifiers

    temporary_id = store.create_temporary(object_id, version_id)

    temporary_path = store._temporary_path(temporary_id)

    assert temporary_path.is_dir()
    assert (temporary_path / "records").is_dir()


def test_create_temporary_returns_unique_ids(
    store: LocalSubmissionStagingStore,
    identifiers: tuple[str, str],
) -> None:
    object_id, version_id = identifiers

    first = store.create_temporary(object_id, version_id)
    second = store.create_temporary(object_id, version_id)

    assert first != second


@pytest.mark.parametrize(
    ("object_id", "version_id"),
    [
        ("", "version-1"),
        ("object-1", ""),
        (None, "version-1"),
        ("object-1", None),
    ],
)
def test_create_temporary_rejects_invalid_identifiers(
    store: LocalSubmissionStagingStore,
    object_id: str,
    version_id: str,
) -> None:
    with pytest.raises(ValueError):
        store.create_temporary(object_id, version_id)


def test_temporary_path_rejects_invalid_uuid(
    store: LocalSubmissionStagingStore,
) -> None:
    with pytest.raises(ValueError):
        store._temporary_path("../../outside")


# ----------------------------------------------------------------------
# Writing records
# ----------------------------------------------------------------------


def test_write_record_creates_record_file(
    store: LocalSubmissionStagingStore,
    identifiers: tuple[str, str],
) -> None:
    object_id, version_id = identifiers
    temporary_id = store.create_temporary(object_id, version_id)

    data = b"encrypted-record-data"

    record_file = store.write_record(
        temporary_id,
        "chunk-001",
        data,
    )

    record_path = store._temporary_path(temporary_id) / record_file

    assert record_path.is_file()
    assert record_path.read_bytes() == data


def test_write_record_returns_relative_path(
    store: LocalSubmissionStagingStore,
    identifiers: tuple[str, str],
) -> None:
    object_id, version_id = identifiers
    temporary_id = store.create_temporary(object_id, version_id)

    record_file = store.write_record(
        temporary_id,
        "chunk-001",
        b"record",
    )

    assert not Path(record_file).is_absolute()
    assert record_file.startswith("records/")


def test_write_record_rejects_duplicate_chunk_id(
    store: LocalSubmissionStagingStore,
    identifiers: tuple[str, str],
) -> None:
    object_id, version_id = identifiers
    temporary_id = store.create_temporary(object_id, version_id)

    store.write_record(temporary_id, "chunk-001", b"first")

    with pytest.raises(FileExistsError):
        store.write_record(temporary_id, "chunk-001", b"second")


def test_write_record_rejects_non_bytes_data(
    store: LocalSubmissionStagingStore,
    identifiers: tuple[str, str],
) -> None:
    object_id, version_id = identifiers
    temporary_id = store.create_temporary(object_id, version_id)

    with pytest.raises(TypeError):
        store.write_record(
            temporary_id,
            "chunk-001",
            "not-bytes",  # type: ignore[arg-type]
        )


def test_write_record_rejects_empty_chunk_id(
    store: LocalSubmissionStagingStore,
    identifiers: tuple[str, str],
) -> None:
    object_id, version_id = identifiers
    temporary_id = store.create_temporary(object_id, version_id)

    with pytest.raises(ValueError):
        store.write_record(temporary_id, "", b"record")


def test_write_record_rejects_unknown_temporary_area(
    store: LocalSubmissionStagingStore,
) -> None:
    with pytest.raises(FileNotFoundError):
        store.write_record(
            str(uuid.uuid4()),
            "chunk-001",
            b"record",
        )


# ----------------------------------------------------------------------
# Writing manifest
# ----------------------------------------------------------------------


def test_write_manifest_creates_manifest_file(
    store: LocalSubmissionStagingStore,
    identifiers: tuple[str, str],
) -> None:
    object_id, version_id = identifiers
    temporary_id = store.create_temporary(object_id, version_id)

    manifest = b'{"status":"COMPLETE","record_count":0}'

    store.write_manifest(temporary_id, manifest)

    manifest_path = store._temporary_path(temporary_id) / "manifest.json"

    assert manifest_path.is_file()
    assert manifest_path.read_bytes() == manifest


def test_write_manifest_rejects_duplicate_manifest(
    store: LocalSubmissionStagingStore,
    identifiers: tuple[str, str],
) -> None:
    object_id, version_id = identifiers
    temporary_id = store.create_temporary(object_id, version_id)

    store.write_manifest(temporary_id, b"first")

    with pytest.raises(FileExistsError):
        store.write_manifest(temporary_id, b"second")


def test_write_manifest_rejects_unknown_temporary_area(
    store: LocalSubmissionStagingStore,
) -> None:
    with pytest.raises(FileNotFoundError):
        store.write_manifest(str(uuid.uuid4()), b"manifest")


# ----------------------------------------------------------------------
# Finalization
# ----------------------------------------------------------------------


def test_finalize_publishes_submission_atomically(
    store: LocalSubmissionStagingStore,
    identifiers: tuple[str, str],
) -> None:
    object_id, version_id = identifiers
    temporary_id = store.create_temporary(object_id, version_id)

    record = b"encrypted-record"
    manifest = b'{"status":"COMPLETE","record_count":1}'

    store.write_record(temporary_id, "chunk-001", record)
    store.write_manifest(temporary_id, manifest)

    store.finalize(temporary_id, object_id, version_id)

    assert store.exists(object_id, version_id)

    assert (
        store.read_record(
            object_id,
            version_id,
            "chunk-001",
        )
        == record
    )

    assert (
        store.read_manifest(
            object_id,
            version_id,
        )
        == manifest
    )

    assert not store._temporary_path(temporary_id).exists()


def test_finalize_rejects_missing_manifest(
    store: LocalSubmissionStagingStore,
    identifiers: tuple[str, str],
) -> None:
    object_id, version_id = identifiers
    temporary_id = store.create_temporary(object_id, version_id)

    with pytest.raises(FileNotFoundError):
        store.finalize(temporary_id, object_id, version_id)

    assert store._temporary_path(temporary_id).is_dir()


def test_finalize_rejects_missing_records_directory(
    store: LocalSubmissionStagingStore,
    identifiers: tuple[str, str],
) -> None:
    object_id, version_id = identifiers
    temporary_id = store.create_temporary(object_id, version_id)

    temporary_path = store._temporary_path(temporary_id)
    (temporary_path / "records").rmdir()

    store.write_manifest(temporary_id, b"manifest")

    with pytest.raises(FileNotFoundError):
        store.finalize(temporary_id, object_id, version_id)


def test_finalize_rejects_unknown_temporary_area(
    store: LocalSubmissionStagingStore,
    identifiers: tuple[str, str],
) -> None:
    object_id, version_id = identifiers

    with pytest.raises(FileNotFoundError):
        store.finalize(
            str(uuid.uuid4()),
            object_id,
            version_id,
        )


def test_finalize_does_not_overwrite_existing_submission(
    store: LocalSubmissionStagingStore,
    identifiers: tuple[str, str],
) -> None:
    object_id, version_id = identifiers

    first = store.create_temporary(object_id, version_id)
    store.write_manifest(first, b"first")
    store.finalize(first, object_id, version_id)

    second = store.create_temporary(object_id, version_id)
    store.write_manifest(second, b"second")

    with pytest.raises(FileExistsError):
        store.finalize(second, object_id, version_id)

    assert store.read_manifest(object_id, version_id) == b"first"
    assert store._temporary_path(second).is_dir()


# ----------------------------------------------------------------------
# Reading finalized submissions
# ----------------------------------------------------------------------


def test_read_record_rejects_unknown_submission(
    store: LocalSubmissionStagingStore,
    identifiers: tuple[str, str],
) -> None:
    object_id, version_id = identifiers

    with pytest.raises(FileNotFoundError):
        store.read_record(object_id, version_id, "chunk-001")


def test_read_manifest_rejects_unknown_submission(
    store: LocalSubmissionStagingStore,
    identifiers: tuple[str, str],
) -> None:
    object_id, version_id = identifiers

    with pytest.raises(FileNotFoundError):
        store.read_manifest(object_id, version_id)


def test_read_record_rejects_unknown_chunk(
    store: LocalSubmissionStagingStore,
    identifiers: tuple[str, str],
) -> None:
    object_id, version_id = identifiers
    temporary_id = store.create_temporary(object_id, version_id)

    store.write_manifest(temporary_id, b"manifest")
    store.finalize(temporary_id, object_id, version_id)

    with pytest.raises(FileNotFoundError):
        store.read_record(object_id, version_id, "unknown-chunk")


# ----------------------------------------------------------------------
# Exists
# ----------------------------------------------------------------------


def test_exists_returns_false_before_finalization(
    store: LocalSubmissionStagingStore,
    identifiers: tuple[str, str],
) -> None:
    object_id, version_id = identifiers
    store.create_temporary(object_id, version_id)

    assert not store.exists(object_id, version_id)


def test_exists_returns_true_after_finalization(
    store: LocalSubmissionStagingStore,
    identifiers: tuple[str, str],
) -> None:
    object_id, version_id = identifiers
    temporary_id = store.create_temporary(object_id, version_id)

    store.write_manifest(temporary_id, b"manifest")
    store.finalize(temporary_id, object_id, version_id)

    assert store.exists(object_id, version_id)


# ----------------------------------------------------------------------
# Cleanup
# ----------------------------------------------------------------------


def test_discard_temporary_removes_directory(
    store: LocalSubmissionStagingStore,
    identifiers: tuple[str, str],
) -> None:
    object_id, version_id = identifiers
    temporary_id = store.create_temporary(object_id, version_id)

    store.write_record(temporary_id, "chunk-001", b"record")

    temporary_path = store._temporary_path(temporary_id)
    assert temporary_path.is_dir()

    store.discard_temporary(temporary_id)

    assert not temporary_path.exists()


def test_discard_temporary_is_idempotent(
    store: LocalSubmissionStagingStore,
) -> None:
    temporary_id = str(uuid.uuid4())

    store.discard_temporary(temporary_id)
    store.discard_temporary(temporary_id)


def test_discard_temporary_rejects_invalid_id(
    store: LocalSubmissionStagingStore,
) -> None:
    with pytest.raises(ValueError):
        store.discard_temporary("../../outside")


# ----------------------------------------------------------------------
# Empty submission
# ----------------------------------------------------------------------


def test_finalize_accepts_empty_submission(
    store: LocalSubmissionStagingStore,
    identifiers: tuple[str, str],
) -> None:
    object_id, version_id = identifiers
    temporary_id = store.create_temporary(object_id, version_id)

    manifest = b'{"status":"COMPLETE","record_count":0,"total_bytes":0}'

    store.write_manifest(temporary_id, manifest)
    store.finalize(temporary_id, object_id, version_id)

    assert store.exists(object_id, version_id)
    assert store.read_manifest(object_id, version_id) == manifest
