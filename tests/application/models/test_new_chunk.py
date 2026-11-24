import hashlib
import uuid
import pytest

from engram.application.models import NewChunk
from engram.metadata.logical.models import Chunk as LogicalChunk
from engram.processing.artifacts import Chunk as ProcessingChunk



def make_pair(data=b"sample"):
    digest = hashlib.sha256(data).digest()
    artifact = ProcessingChunk(0, 0, len(data), digest.hex(), data)
    logical = LogicalChunk(str(uuid.uuid4()), str(uuid.uuid4()), digest, len(data), 1)
    return logical, artifact


def test_new_chunk_pair_validates_size_and_hash():
    logical, artifact = make_pair()
    assert NewChunk(logical, artifact)
    other = ProcessingChunk(0, 0, 3, hashlib.sha256(b"bad").hexdigest(), b"bad")
    with pytest.raises(ValueError):
        NewChunk(logical, other)
