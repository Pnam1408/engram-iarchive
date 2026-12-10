from engram.metadata.logical.models import Version
from engram.application.models.storage_submission import StorageSubmission
from engram.commitment.version.service import (
    VersionCommitmentService,
)
from engram.security.ed25519 import verify_ed25519_signature


class StorageSubmissionVerifier:
    """Verify signatures binding a Version Manifest to submitted ciphertext."""

    def __init__(
        self,
        commitment_service: VersionCommitmentService,
    ) -> None:
        self._commitments = commitment_service

    def verify(
        self,
        version: Version,
        submission: StorageSubmission,
        public_key: bytes,
    ) -> bool:
        if not isinstance(version, Version):
            return False

        if not isinstance(submission, StorageSubmission):
            return False

        if submission.version_id != version.version_id:
            return False

        submission_hash = self._commitments.compute_storage_submission_hash(
            version,
            submission.encrypted_chunk_root,
        )

        return verify_ed25519_signature(
            public_key=public_key,
            payload=submission_hash,
            signature=submission.signature,
        )
