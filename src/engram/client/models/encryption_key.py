from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class EncryptionKey:
    """AES-256 key material; repr intentionally excludes the secret bytes."""

    key_id: str
    key: bytes = field(repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.key_id, str):
            raise TypeError("key_id must be a string")
        if not self.key_id:
            raise ValueError("key_id must not be empty")
        if not isinstance(self.key, bytes):
            raise TypeError("key must be bytes")
        if len(self.key) != 32:
            raise ValueError("key must contain exactly 32 bytes for AES-256")
