from engram.metadata.logical.models import Version
from engram.commitment.version.service import (
    VersionCommitmentService,
)
from engram.security.ed25519 import verify_ed25519_signature


class VersionSignatureVerifier:
    """Verify signatures over Version Manifest Hash values."""

    def __init__(
        self,
        commitment_service: VersionCommitmentService,
    ) -> None:
        self._commitments = commitment_service

    def verify(
        self,
        version: Version,
        public_key: bytes,
    ) -> bool:
        if not isinstance(version, Version):
            return False

        manifest_hash = self._commitments.compute_manifest_hash(version)

        return verify_ed25519_signature(
            public_key=public_key,
            payload=manifest_hash,
            signature=version.signature,
        )
