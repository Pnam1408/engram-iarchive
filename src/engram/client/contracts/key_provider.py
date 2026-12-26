from typing import Protocol


from ..models.encryption_key import EncryptionKey


class KeyProvider(Protocol):
    """Supplies encryption key material to the Client for an Object."""

    def get_key(self, object_id: str) -> EncryptionKey:
        """Return the key currently designated for encrypting new data of Object."""
        ...
