import pytest

from engram.application.models import EncryptionKey


def test_key_repr_does_not_expose_secret():
    secret = b"x" * 32
    assert "x" * 32 not in repr(EncryptionKey("key-1", secret))


def test_requires_aes256_key_length():
    with pytest.raises(ValueError):
        EncryptionKey("key-1", b"short")
