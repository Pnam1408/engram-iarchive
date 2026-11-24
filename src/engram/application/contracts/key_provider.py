from typing import Protocol


from engram.application.models.encryption_key import EncryptionKey



class KeyProvider(Protocol):
    """Supplies encryption key material for an Object to the Application."""


    def get_key(self, object_id: str) -> EncryptionKey:
        """Return the key currently designated for encrypting new data of Object."""
        ...
