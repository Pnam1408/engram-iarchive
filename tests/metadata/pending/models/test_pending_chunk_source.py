from uuid import uuid4

import pytest

from engram.metadata.pending.models import PendingChunkSource


def make_source(**overrides):
    values = {
        "object_id": "object-1",
        "chunk_id": str(uuid4()),
        "source_version_id": str(uuid4()),
    }
    values.update(overrides)
    return PendingChunkSource(**values)


def test_create_valid_pending_chunk_source():
    source = make_source()

    assert source.object_id == "object-1"
    assert source.chunk_id
    assert source.source_version_id


def test_pending_chunk_source_is_immutable():
    source = make_source()

    with pytest.raises(AttributeError):
        source.object_id = "another-object"


@pytest.mark.parametrize(
    "field",
    ["object_id", "chunk_id", "source_version_id"],
)
@pytest.mark.parametrize("value", ["", "   ", None, 123])
def test_rejects_invalid_field_type_or_empty_value(field, value):
    with pytest.raises((TypeError, ValueError)):
        make_source(**{field: value})


@pytest.mark.parametrize(
    "field",
    ["chunk_id", "source_version_id"],
)
@pytest.mark.parametrize(
    "value",
    [
        "not-a-uuid",
        "00000000-0000-0000-0000-000000000000",
        "00000000-0000-1000-8000-000000000000",
    ],
)
def test_rejects_invalid_uuid4(field, value):
    with pytest.raises(ValueError):
        make_source(**{field: value})


def test_accepts_uuid4():
    chunk_id = str(uuid4())
    version_id = str(uuid4())

    source = PendingChunkSource(
        object_id="object-1",
        chunk_id=chunk_id,
        source_version_id=version_id,
    )

    assert source.chunk_id == chunk_id
    assert source.source_version_id == version_id
