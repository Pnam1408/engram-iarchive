from uuid import uuid4

import pytest

from engram.infrastructure.generation_buffer import (
    GenerationBufferFactory,
    IncompleteGenerationBufferError,
    InvalidGenerationBufferIdError,
)


def test_open_creates_buffer_and_returns_same_instance(tmp_path):
    factory = GenerationBufferFactory(tmp_path / "buffers")
    generation_id = str(uuid4())

    first = factory.open(generation_id)
    second = factory.open(generation_id)

    assert first is second
    assert factory.exists(generation_id)
    assert first.generation_id == generation_id
    assert first.state.value == "OPEN"


def test_close_then_reopen_preserves_existing_buffer(tmp_path):
    factory = GenerationBufferFactory(tmp_path / "buffers")
    generation_id = str(uuid4())

    first = factory.open(generation_id)
    factory.close(generation_id)

    reopened = factory.open(generation_id)

    assert reopened.generation_id == generation_id
    assert reopened.state.value == "OPEN"
    assert reopened.get_snapshot().entry_count == 0


def test_empty_orphan_directory_can_be_initialized(tmp_path):
    root = tmp_path / "buffers"
    generation_id = str(uuid4())
    (root / generation_id).mkdir(parents=True)

    factory = GenerationBufferFactory(root)
    buffer = factory.open(generation_id)

    assert buffer.generation_id == generation_id
    assert buffer.state.value == "OPEN"


def test_nonempty_incomplete_directory_fails_closed(tmp_path):
    root = tmp_path / "buffers"
    generation_id = str(uuid4())
    directory = root / generation_id
    directory.mkdir(parents=True)
    (directory / "payload.dat").write_bytes(b"some data")

    factory = GenerationBufferFactory(root)

    with pytest.raises(IncompleteGenerationBufferError):
        factory.open(generation_id)


@pytest.mark.parametrize("value", ["../escape", "not-a-uuid", ""])
def test_rejects_invalid_generation_id(tmp_path, value):
    factory = GenerationBufferFactory(tmp_path / "buffers")

    with pytest.raises(InvalidGenerationBufferIdError):
        factory.open(value)


def test_close_all_closes_cached_buffers(tmp_path):
    factory = GenerationBufferFactory(tmp_path / "buffers")
    ids = [str(uuid4()), str(uuid4())]

    buffers = [factory.open(generation_id) for generation_id in ids]
    factory.close_all()

    assert factory.open(ids[0]) is not buffers[0]
    assert factory.open(ids[1]) is not buffers[1]
