from uuid import uuid4

import pytest

from engram.application.models import ObjectPendingHead


def test_create_object_pending_head():
    version_id = str(uuid4())

    head = ObjectPendingHead(
        object_id="object-1",
        pending_version_id=version_id,
        sequence=1,
    )

    assert head.object_id == "object-1"
    assert head.pending_version_id == version_id
    assert head.sequence == 1


@pytest.mark.parametrize(
    "object_id",
    [
        "",
        " ",
        "\t",
        "\n",
        None,
        123,
    ],
)
def test_reject_invalid_object_id(object_id):
    with pytest.raises((TypeError, ValueError)):
        ObjectPendingHead(
            object_id=object_id,
            pending_version_id=str(uuid4()),
            sequence=1,
        )


@pytest.mark.parametrize(
    "version_id",
    [
        "",
        "not-a-uuid",
        "object-version-1",
        None,
        123,
    ],
)
def test_reject_invalid_pending_version_id(version_id):
    with pytest.raises((TypeError, ValueError)):
        ObjectPendingHead(
            object_id="object-1",
            pending_version_id=version_id,
            sequence=1,
        )


@pytest.mark.parametrize(
    "sequence",
    [
        0,
        -1,
        -100,
    ],
)
def test_reject_non_positive_sequence(sequence):
    with pytest.raises(ValueError):
        ObjectPendingHead(
            object_id="object-1",
            pending_version_id=str(uuid4()),
            sequence=sequence,
        )


@pytest.mark.parametrize(
    "sequence",
    [
        True,
        False,
        1.0,
        "1",
        None,
    ],
)
def test_reject_non_integer_sequence(sequence):
    with pytest.raises(TypeError):
        ObjectPendingHead(
            object_id="object-1",
            pending_version_id=str(uuid4()),
            sequence=sequence,
        )


def test_object_pending_head_is_immutable():
    head = ObjectPendingHead(
        object_id="object-1",
        pending_version_id=str(uuid4()),
        sequence=1,
    )

    with pytest.raises(AttributeError):
        head.sequence = 2
