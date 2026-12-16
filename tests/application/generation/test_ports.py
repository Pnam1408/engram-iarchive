from __future__ import annotations

from uuid import uuid4

from engram.application.generation.ports import GenerationBufferPort
from engram.infrastructure.generation_buffer import LocalGenerationBuffer


def test_local_generation_buffer_structurally_implements_port(tmp_path):
    buffer = LocalGenerationBuffer(tmp_path, str(uuid4()))
    try:
        assert isinstance(buffer, GenerationBufferPort)
    finally:
        buffer.close()
