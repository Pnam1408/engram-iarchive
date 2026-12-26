import pytest

from engram.client.models import (
    PreparedSubmissionStatus,
    SubmissionResumeOutcome,
    SubmissionResumeReport,
    SubmissionResumeResult,
)


def _result(version_id, outcome, final_status, **kwargs):
    return SubmissionResumeResult(
        object_id="object-1",
        version_id=version_id,
        initial_status=PreparedSubmissionStatus.PREPARED,
        final_status=final_status,
        outcome=outcome,
        **kwargs,
    )


def test_resume_result_validates_completed_and_rejected_outcomes():
    completed = _result(
        "version-1",
        SubmissionResumeOutcome.COMPLETED,
        PreparedSubmissionStatus.RECONCILED,
    )
    rejected = _result(
        "version-2",
        SubmissionResumeOutcome.REJECTED,
        PreparedSubmissionStatus.REJECTED,
        error_code="InvalidVersionSignatureError",
    )

    assert completed.outcome is SubmissionResumeOutcome.COMPLETED
    assert rejected.error_code == "InvalidVersionSignatureError"


def test_resume_result_rejects_inconsistent_outcome_status():
    with pytest.raises(ValueError):
        _result(
            "version-1",
            SubmissionResumeOutcome.COMPLETED,
            PreparedSubmissionStatus.SUBMITTED,
        )

    with pytest.raises(ValueError):
        _result(
            "version-2",
            SubmissionResumeOutcome.REJECTED,
            PreparedSubmissionStatus.REJECTED,
        )


def test_resume_report_aggregates_outcomes():
    report = SubmissionResumeReport(
        results=(
            _result(
                "version-1",
                SubmissionResumeOutcome.COMPLETED,
                PreparedSubmissionStatus.RECONCILED,
            ),
            _result(
                "version-2",
                SubmissionResumeOutcome.PENDING,
                PreparedSubmissionStatus.ADMITTED,
            ),
            _result(
                "version-3",
                SubmissionResumeOutcome.REJECTED,
                PreparedSubmissionStatus.REJECTED,
                error_code="InvalidEncryptedChunkSubmissionError",
            ),
            _result(
                "version-4",
                SubmissionResumeOutcome.FAILED,
                PreparedSubmissionStatus.SUBMITTED,
                error_code="ClientStateReconciliationConflict",
            ),
        )
    )

    assert report.total_count == 4
    assert report.completed_count == 1
    assert report.pending_count == 1
    assert report.rejected_count == 1
    assert report.failed_count == 1


def test_resume_report_rejects_duplicate_object_version_pair():
    item = _result(
        "version-1",
        SubmissionResumeOutcome.PENDING,
        PreparedSubmissionStatus.PREPARED,
    )
    with pytest.raises(ValueError):
        SubmissionResumeReport(results=(item, item))
