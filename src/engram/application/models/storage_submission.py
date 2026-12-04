from dataclasses import dataclass
from uuid import UUID


@dataclass(frozen=True, slots=True)
class StorageSubmission:
    """
    Storage-specific envelope linked to a signed logical Version.

    encrypted_chunk_root covers only the new encrypted chunks transmitted
    with this submission; reused chunks from earlier Versions are excluded.
    """

    version_id: str
    encrypted_chunk_root: bytes
    signature: bytes

    def __post_init__(self) -> None:
        if not isinstance(self.version_id, str):
            raise TypeError("version_id must be a string")
        try:
            UUID(self.version_id)
        except (ValueError, AttributeError) as exc:
            raise ValueError("version_id must be a valid UUID") from exc

        if not isinstance(self.encrypted_chunk_root, bytes):
            raise TypeError("encrypted_chunk_root must be bytes")
        if len(self.encrypted_chunk_root) != 32:
            raise ValueError("encrypted_chunk_root must contain exactly 32 bytes")

        if not isinstance(self.signature, bytes):
            raise TypeError("signature must be bytes")
        if len(self.signature) != 64:
            raise ValueError("signature must contain exactly 64 bytes")
