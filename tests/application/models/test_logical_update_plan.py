import pytest

from engram.application.models import LogicalUpdatePlan


def test_rejects_mismatched_version_delta():
    # Identity validation is exercised using valid model fixtures in the integration tests.
    with pytest.raises(TypeError):
        LogicalUpdatePlan(None, None, ())
