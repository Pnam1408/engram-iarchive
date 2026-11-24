import pytest

from engram.application.models import UpdateRequest, UpdateStrategyType


def test_valid_update_request():
    request = UpdateRequest("object-1", b"data", UpdateStrategyType.APPEND, 0)
    assert request.expected_head_sequence == 0



@pytest.mark.parametrize("value", [True, -1, 1.5, "1"])
def test_invalid_expected_head_sequence(value):
    with pytest.raises((TypeError, ValueError)):
        UpdateRequest("object-1", b"data", UpdateStrategyType.APPEND, value)



def test_rejects_invalid_types():
    with pytest.raises(TypeError):
        UpdateRequest("object-1", "data", UpdateStrategyType.APPEND, 0)
    with pytest.raises(TypeError):
        UpdateRequest("object-1", b"data", "append", 0)
