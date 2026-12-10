from uuid import uuid4

import pytest
from dataclasses import replace
from engram.application.coordination import ObjectLockManager
from engram.application.services.pending_version_admission import (
    AdmissionHeadConflictError,
    InvalidVersionCandidateError,
    VersionAdmissionCoordinator,
)
from engram.application.verification import (
    StorageSubmissionVerifier,
    VersionSignatureVerifier,
)
from engram.commitment.version import VersionCommitmentService
from engram.metadata.database import MetadataDB
from engram.metadata.logical.models import (
    Object,
    VersionDelta,
)
from engram.metadata.logical.repositories import (
    ObjectRepository,
    VersionRepository,
    VersionDeltaRepository,
)
from engram.metadata.logical.services import (
    Ed25519VersionSigner,
    VersionBuilder,
)
from engram.application.models import (
    ObjectPendingHead,
    PendingVersion,
    StorageSubmission,
)
from engram.metadata.pending.repositories import (
    ObjectPendingHeadRepository,
    PendingVersionRepository,
)


@pytest.fixture
def db(tmp_path):
    database = MetadataDB(tmp_path / "metadata.db")
    try:
        yield database
    finally:
        database.close()


@pytest.fixture
def admission(db):
    commitment_service = VersionCommitmentService()

    return VersionAdmissionCoordinator(
        db,
        lock_manager=ObjectLockManager(),
        commitment_service=commitment_service,
        object_repository=ObjectRepository(db),
        version_repository=VersionRepository(db),
        pending_version_repository=PendingVersionRepository(db),
        pending_head_repository=ObjectPendingHeadRepository(db),
        version_signature_verifier=VersionSignatureVerifier(
            commitment_service=commitment_service,
        ),
        storage_submission_verifier=StorageSubmissionVerifier(
            commitment_service=commitment_service,
        ),
        clock_ms=lambda: 1000,
    )


def create_object(db, object_id="object-A"):
    obj = Object(
        object_id,
        created_at=10,
        updated_at=10,
    )

    with db.batch() as batch:
        ObjectRepository(db).put(obj, batch)
        batch.commit()

    return obj


def build_candidate(
    obj,
    *,
    parent=None,
    sequence=1,
    created_at=20,
    signer=None,
    commitment_service=None,
):
    signer = signer or Ed25519VersionSigner.generate()
    commitment_service = commitment_service or VersionCommitmentService()

    delta = VersionDelta(
        object_id=obj.object_id,
        version_id=str(uuid4()),
        sequence=sequence,
        added_chunks=(),
        removed_chunk_ref_ids=(),
        created_at=created_at,
    )

    result = VersionBuilder().build(
        object=obj,
        parent_version=parent,
        delta=delta,
        signer=signer,
    )

    encrypted_chunk_root = b"r" * 32

    submission_hash = commitment_service.compute_storage_submission_hash(
        result.version,
        encrypted_chunk_root,
    )

    submission = StorageSubmission(
        version_id=result.version.version_id,
        encrypted_chunk_root=encrypted_chunk_root,
        signature=signer.sign(submission_hash),
    )

    return result, submission


def test_admit_first_version_creates_pending_records(db, admission):
    obj = create_object(db)

    commitment_service = VersionCommitmentService()
    result, submission = build_candidate(
        obj,
        commitment_service=commitment_service,
    )

    pending = admission.admit(
        result.version,
        result.delta,
        submission,
    )

    assert isinstance(pending, PendingVersion)
    assert pending.version == result.version
    assert pending.delta == result.delta
    assert pending.storage_submission == submission
    assert pending.admitted_at == 1000

    stored_pending = PendingVersionRepository(db).get(
        obj.object_id,
        1,
    )
    assert stored_pending == pending

    head = ObjectPendingHeadRepository(db).get(obj.object_id)

    assert head == ObjectPendingHead(
        object_id=obj.object_id,
        pending_version_id=result.version.version_id,
        sequence=1,
    )

    # Admission không được cập nhật committed Object head.
    assert ObjectRepository(db).get(obj.object_id) == obj
    assert VersionRepository(db).get(obj.object_id, 1) is None
    assert VersionDeltaRepository(db).get(obj.object_id, 1) is None


def test_admit_second_version_uses_pending_version_as_parent(db, admission):
    obj = create_object(db)
    commitment_service = VersionCommitmentService()

    first, first_submission = build_candidate(
        obj,
        sequence=1,
        created_at=20,
        commitment_service=commitment_service,
    )

    admission.admit(
        first.version,
        first.delta,
        first_submission,
    )

    # Object committed head vẫn là 0.

    from dataclasses import replace

    unchanged_obj = ObjectRepository(db).get(obj.object_id)

    virtual_obj = replace(
        unchanged_obj,
        head_sequence=1,
        head_version_id=first.version.version_id,
        updated_at=first.version.created_at,
    )

    second, second_submission = build_candidate(
        virtual_obj,
        parent=first.version,
        sequence=2,
        created_at=30,
        commitment_service=commitment_service,
    )

    pending_second = admission.admit(
        second.version,
        second.delta,
        second_submission,
    )

    assert pending_second.version == second.version

    pending_versions = PendingVersionRepository(db).list_for_object(
        obj.object_id,
    )

    assert len(pending_versions) == 2
    assert pending_versions[0].version.version_id == first.version.version_id
    assert pending_versions[1].version.version_id == second.version.version_id

    head = ObjectPendingHeadRepository(db).get(obj.object_id)

    assert head == ObjectPendingHead(
        object_id=obj.object_id,
        pending_version_id=second.version.version_id,
        sequence=2,
    )

    # Parent của version thứ hai phải là version pending thứ nhất.
    assert second.version.parent_version_id == first.version.version_id

    # Chưa có committed version nào.
    assert ObjectRepository(db).get(obj.object_id).head_sequence == 0
    assert VersionRepository(db).list_versions(obj.object_id) == ()


def test_admit_rejects_invalid_version_signature(db, admission):

    obj = create_object(db)
    result, submission = build_candidate(obj)

    tampered_version = replace(
        result.version,
        signature=b"x" * 64,
    )

    with pytest.raises(Exception):
        admission.admit(
            tampered_version,
            result.delta,
            submission,
        )

    assert PendingVersionRepository(db).list_for_object(obj.object_id) == ()
    assert ObjectPendingHeadRepository(db).get(obj.object_id) is None


def test_admit_rejects_invalid_storage_submission_signature(db, admission):
    from dataclasses import replace

    obj = create_object(db)
    result, submission = build_candidate(obj)

    tampered_submission = replace(
        submission,
        signature=b"x" * 64,
    )

    with pytest.raises(Exception):
        admission.admit(
            result.version,
            result.delta,
            tampered_submission,
        )

    assert PendingVersionRepository(db).list_for_object(obj.object_id) == ()
    assert ObjectPendingHeadRepository(db).get(obj.object_id) is None


def test_admit_rejects_candidate_with_wrong_parent(db, admission):
    obj = create_object(db)
    commitment_service = VersionCommitmentService()

    first, first_submission = build_candidate(
        obj,
        sequence=1,
        created_at=20,
        commitment_service=commitment_service,
    )

    admission.admit(
        first.version,
        first.delta,
        first_submission,
    )

    virtual_obj = replace(
        obj,
        head_sequence=1,
        head_version_id=first.version.version_id,
        updated_at=first.version.created_at,
    )

    second, second_submission = build_candidate(
        virtual_obj,
        parent=first.version,
        sequence=2,
        created_at=30,
        commitment_service=commitment_service,
    )

    tampered_version = replace(
        second.version,
        parent_version_id=str(uuid4()),
    )

    with pytest.raises(AdmissionHeadConflictError):
        admission.admit(
            tampered_version,
            second.delta,
            second_submission,
        )

    pending_versions = PendingVersionRepository(db).list_for_object(
        obj.object_id,
    )

    assert len(pending_versions) == 1
    assert pending_versions[0].version == first.version

    assert ObjectPendingHeadRepository(db).get(obj.object_id).sequence == 1


def test_admit_rejects_candidate_with_wrong_sequence(db, admission):
    from dataclasses import replace

    from engram.application.services.pending_version_admission import (
        AdmissionHeadConflictError,
    )

    obj = create_object(db)
    commitment_service = VersionCommitmentService()

    parent, parent_submission = build_candidate(
        obj,
        commitment_service=commitment_service,
    )

    virtual_obj = replace(
        obj,
        head_sequence=1,
        head_version_id=parent.version.version_id,
        updated_at=parent.version.created_at,
    )

    second, second_submission = build_candidate(
        virtual_obj,
        parent=parent.version,
        sequence=2,
        created_at=30,
        commitment_service=commitment_service,
    )

    # Chưa admit parent, nên Pending Head vẫn chưa tồn tại.
    with pytest.raises(AdmissionHeadConflictError):
        admission.admit(
            second.version,
            second.delta,
            second_submission,
        )

    assert PendingVersionRepository(db).list_for_object(obj.object_id) == ()
    assert ObjectPendingHeadRepository(db).get(obj.object_id) is None


def test_admit_rejects_candidate_with_wrong_delta_root(db, admission):
    from dataclasses import replace

    obj = create_object(db)
    result, submission = build_candidate(obj)

    tampered_version = replace(
        result.version,
        delta_root=b"x" * 32,
    )

    with pytest.raises(InvalidVersionCandidateError):
        admission.admit(
            tampered_version,
            result.delta,
            submission,
        )

    assert PendingVersionRepository(db).list_for_object(obj.object_id) == ()
    assert ObjectPendingHeadRepository(db).get(obj.object_id) is None
