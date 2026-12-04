from engram.commitment.version import VersionCommitmentService
from engram.metadata.logical.models import Version
from engram.metadata.logical.services.version_signer import verify_ed25519_signature
from engram.application.models import StorageSubmission


class InvalidStorageSubmissionSignatureError(ValueError):
    """The storage submission signature is invalid or not bound to this Version."""


class StorageSubmissionVerifier:
    """Verifies the Client signature binding a Version Manifest to ciphertext."""

    def __init__(self, commitments: VersionCommitmentService | None = None) -> None:
        self._commitments = commitments or VersionCommitmentService()

    def verify(self, version: Version, submission: StorageSubmission) -> None:
        if not isinstance(version, Version):
            raise TypeError("version must be a Version")
        if not isinstance(submission, StorageSubmission):
            raise TypeError("submission must be a StorageSubmission")
        if submission.version_id != version.version_id:
            raise InvalidStorageSubmissionSignatureError(
                "StorageSubmission version_id does not match Version"
            )

        payload = self._commitments.compute_storage_submission_hash(
            version,
            submission.encrypted_chunk_root,
        )
        if not verify_ed25519_signature(
            version.writer_public_key,
            payload,
            submission.signature,
        ):
            raise InvalidStorageSubmissionSignatureError(
                "StorageSubmission Ed25519 signature is invalid"
            )
