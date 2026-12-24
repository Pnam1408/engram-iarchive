import base64
import binascii
from dataclasses import replace

from engram.application.models import (
    PendingVersion,
    CiphertextStatus,
    PendingStorageStatus,
    PendingCommitStatus,
)
from engram.contract import StorageSubmission
from ...database import ColumnFamily, KeyCodec
from ...database.serialization import deserialize
from ...logical.repositories.versions import VersionRepository
from ...logical.repositories.version_deltas import VersionDeltaRepository
from ...repositories import (
    BaseRepository,
    CorruptMetadataError,
    RecordAlreadyExistsError,
    RecordNotFoundError,
    InvalidStateTransitionError,
)


class PendingVersionNotFoundError(RecordNotFoundError):
    """Raised when the requested PendingVersion does not exist."""


class PendingVersionRepository(BaseRepository):
    """Durable PendingVersion records keyed by ObjectID + sequence.

    Candidate data is immutable after admission. Only lifecycle statuses may
    be changed through update_status(). The caller owns and commits the batch.
    """

    _FIELDS = {
        "version",
        "delta",
        "storage_submission",
        "admitted_at",
        "ciphertext_status",
        "storage_status",
        "commit_status",
    }

    _CIPHERTEXT_TRANSITIONS = {
        CiphertextStatus.NOT_RECEIVED: frozenset({CiphertextStatus.RECEIVING}),
        CiphertextStatus.RECEIVING: frozenset(
            {
                CiphertextStatus.RECEIVING,
                CiphertextStatus.VERIFIED,
                CiphertextStatus.INVALID,
            }
        ),
        CiphertextStatus.VERIFIED: frozenset({CiphertextStatus.VERIFIED}),
        CiphertextStatus.INVALID: frozenset({CiphertextStatus.INVALID}),
    }

    _STORAGE_TRANSITIONS = {
        PendingStorageStatus.NOT_STARTED: frozenset(
            {
                PendingStorageStatus.NOT_STARTED,
                PendingStorageStatus.IN_PROGRESS,
                PendingStorageStatus.READY,
            }
        ),
        PendingStorageStatus.IN_PROGRESS: frozenset(
            {
                PendingStorageStatus.IN_PROGRESS,
                PendingStorageStatus.READY,
                PendingStorageStatus.UNRECOVERABLE,
            }
        ),
        PendingStorageStatus.READY: frozenset({PendingStorageStatus.READY}),
        PendingStorageStatus.UNRECOVERABLE: frozenset(
            {PendingStorageStatus.UNRECOVERABLE}
        ),
    }

    _COMMIT_TRANSITIONS = {
        PendingCommitStatus.PENDING: frozenset(
            {
                PendingCommitStatus.PENDING,
                PendingCommitStatus.COMMITTED,
                PendingCommitStatus.FAILED,
                PendingCommitStatus.CANCELLED,
            }
        ),
        PendingCommitStatus.COMMITTED: frozenset({PendingCommitStatus.COMMITTED}),
        PendingCommitStatus.FAILED: frozenset({PendingCommitStatus.FAILED}),
        PendingCommitStatus.CANCELLED: frozenset({PendingCommitStatus.CANCELLED}),
    }

    @staticmethod
    def _to_dict(pending: PendingVersion) -> dict:
        return {
            "version": VersionRepository._to_dict(pending.version),
            "delta": VersionDeltaRepository._to_dict(pending.delta),
            "storage_submission": {
                "version_id": pending.storage_submission.version_id,
                "encrypted_chunk_root": base64.b64encode(
                    pending.storage_submission.encrypted_chunk_root
                ).decode("ascii"),
                "signature": base64.b64encode(
                    pending.storage_submission.signature
                ).decode("ascii"),
            },
            "admitted_at": pending.admitted_at,
            "ciphertext_status": pending.ciphertext_status.value,
            "storage_status": pending.storage_status.value,
            "commit_status": pending.commit_status.value,
        }

    @classmethod
    def _from_dict(cls, data: dict) -> PendingVersion:
        cls._require_fields(data, cls._FIELDS, "PendingVersion")
        submission_data = data["storage_submission"]
        if not isinstance(submission_data, dict):
            raise ValueError("storage_submission must be an object")
        cls._require_fields(
            submission_data,
            {"version_id", "encrypted_chunk_root", "signature"},
            "StorageSubmission",
        )

        def decode(value, field: str) -> bytes:
            if not isinstance(value, str):
                raise ValueError(f"{field} must be a Base64 string")
            try:
                return base64.b64decode(value, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ValueError(f"Invalid Base64 value for {field}") from exc

        return PendingVersion(
            version=VersionRepository._from_dict(data["version"]),
            delta=VersionDeltaRepository._from_dict(data["delta"]),
            storage_submission=StorageSubmission(
                version_id=submission_data["version_id"],
                encrypted_chunk_root=decode(
                    submission_data["encrypted_chunk_root"],
                    "encrypted_chunk_root",
                ),
                signature=decode(submission_data["signature"], "signature"),
            ),
            admitted_at=data["admitted_at"],
            ciphertext_status=CiphertextStatus(data["ciphertext_status"]),
            storage_status=PendingStorageStatus(data["storage_status"]),
            commit_status=PendingCommitStatus(data["commit_status"]),
        )

    def get(self, object_id: str, sequence: int) -> PendingVersion | None:
        self._require_non_empty_string(object_id, "object_id")
        self._require_non_negative_int(sequence, "sequence")
        if sequence == 0:
            raise ValueError("sequence must be >= 1")
        key = KeyCodec.pending_version_key(object_id, sequence)
        try:
            raw = self.db.get(ColumnFamily.PENDING_VERSIONS, key)
            if raw is None:
                return None
            data = self._require_dict(deserialize(raw), "PendingVersion")
            return self._decode_record(data, object_id, sequence)
        except CorruptMetadataError:
            raise
        except Exception as exc:
            raise CorruptMetadataError("Cannot decode stored PendingVersion") from exc

    def get_by_version_id(
        self,
        object_id: str,
        version_id: str,
    ) -> PendingVersion | None:
        self._require_non_empty_string(object_id, "object_id")
        self._require_non_empty_string(version_id, "version_id")
        prefix = KeyCodec.pending_version_prefix(object_id)
        for key, raw in self.db.iter_prefix(ColumnFamily.PENDING_VERSIONS, prefix):
            sequence = self._sequence_from_key(key, prefix)
            try:
                data = self._require_dict(deserialize(raw), "PendingVersion")
                pending = self._decode_record(data, object_id, sequence)
            except CorruptMetadataError:
                raise
            except Exception as exc:
                raise CorruptMetadataError(
                    "Cannot decode stored PendingVersion"
                ) from exc
            if pending.version.version_id == version_id:
                return pending
        return None

    def list_for_object(
        self,
        object_id: str,
        *,
        start_sequence: int = 1,
        limit: int | None = None,
    ) -> tuple[PendingVersion, ...]:
        self._require_non_empty_string(object_id, "object_id")
        if (
            isinstance(start_sequence, bool)
            or not isinstance(start_sequence, int)
            or start_sequence < 1
        ):
            raise ValueError("start_sequence must be an integer >= 1")
        if limit is not None and (
            isinstance(limit, bool) or not isinstance(limit, int) or limit < 0
        ):
            raise ValueError("limit must be a non-negative integer or None")
        if limit == 0:
            return ()

        prefix = KeyCodec.pending_version_prefix(object_id)
        result = []
        for key, raw in self.db.iter_prefix(ColumnFamily.PENDING_VERSIONS, prefix):
            sequence = self._sequence_from_key(key, prefix)
            if sequence < start_sequence:
                continue
            try:
                data = self._require_dict(deserialize(raw), "PendingVersion")
                result.append(self._decode_record(data, object_id, sequence))
            except CorruptMetadataError:
                raise
            except Exception as exc:
                raise CorruptMetadataError(
                    "Cannot decode stored PendingVersion"
                ) from exc
            if limit is not None and len(result) >= limit:
                break
        return tuple(result)

    def put(self, pending: PendingVersion, batch) -> None:
        if batch is None:
            raise TypeError("batch is required")
        if not isinstance(pending, PendingVersion):
            raise TypeError("pending must be a PendingVersion")
        object_id = pending.version.object_id
        sequence = pending.version.sequence
        key = KeyCodec.pending_version_key(object_id, sequence)
        if self.db.get(ColumnFamily.PENDING_VERSIONS, key) is not None:
            raise RecordAlreadyExistsError(
                f"PendingVersion {object_id!r}/{sequence} already exists"
            )
        if self.get_by_version_id(object_id, pending.version.version_id) is not None:
            raise RecordAlreadyExistsError(
                f"Pending VersionID {pending.version.version_id!r} already exists"
            )
        self._put_batch(
            batch, ColumnFamily.PENDING_VERSIONS, key, self._to_dict(pending)
        )

    def put_or_replace_terminal(self, pending: PendingVersion, batch) -> None:
        """Persist a new candidate, replacing only a terminal record at its sequence.

        Failure recovery rewinds ObjectPendingHead but retains terminal records for
        diagnosis. A corrected candidate may therefore reuse that sequence.
        """
        if batch is None:
            raise TypeError("batch is required")
        if not isinstance(pending, PendingVersion):
            raise TypeError("pending must be a PendingVersion")
        object_id = pending.version.object_id
        sequence = pending.version.sequence
        current = self.get(object_id, sequence)
        if current is None:
            self.put(pending, batch)
            return
        if current.commit_status not in {
            PendingCommitStatus.FAILED,
            PendingCommitStatus.CANCELLED,
        }:
            raise RecordAlreadyExistsError(
                f"PendingVersion {object_id!r}/{sequence} is not terminal"
            )
        existing_by_id = self.get_by_version_id(object_id, pending.version.version_id)
        if existing_by_id is not None and not (
            existing_by_id.version.sequence == sequence
            and existing_by_id.commit_status
            in {PendingCommitStatus.FAILED, PendingCommitStatus.CANCELLED}
            and existing_by_id.version == pending.version
            and existing_by_id.delta == pending.delta
            and existing_by_id.storage_submission == pending.storage_submission
        ):
            raise RecordAlreadyExistsError(
                f"Pending VersionID {pending.version.version_id!r} already exists"
            )
        key = KeyCodec.pending_version_key(object_id, sequence)
        self._put_batch(
            batch, ColumnFamily.PENDING_VERSIONS, key, self._to_dict(pending)
        )

    def update_status(
        self,
        object_id: str,
        sequence: int,
        *,
        ciphertext_status: CiphertextStatus | None = None,
        storage_status: PendingStorageStatus | None = None,
        commit_status: PendingCommitStatus | None = None,
        batch,
    ) -> PendingVersion:
        """Stage a status-only update; the caller must commit ``batch``.

        All supplied statuses are validated together against the current
        aggregate. Call once per PendingVersion per batch: this repository
        reads committed DB state and does not inspect uncommitted batch writes.
        """
        self._require_non_empty_string(object_id, "object_id")
        self._require_non_negative_int(sequence, "sequence")
        if sequence == 0:
            raise ValueError("sequence must be >= 1")
        if batch is None:
            raise TypeError("batch is required")

        self._validate_optional_status(
            ciphertext_status, CiphertextStatus, "ciphertext_status"
        )
        self._validate_optional_status(
            storage_status, PendingStorageStatus, "storage_status"
        )
        self._validate_optional_status(
            commit_status, PendingCommitStatus, "commit_status"
        )

        current = self.get(object_id, sequence)
        if current is None:
            raise PendingVersionNotFoundError(
                f"PendingVersion {object_id!r}/{sequence} does not exist"
            )

        new_ciphertext = (
            current.ciphertext_status
            if ciphertext_status is None
            else ciphertext_status
        )
        new_storage = (
            current.storage_status if storage_status is None else storage_status
        )
        new_commit = current.commit_status if commit_status is None else commit_status

        self._validate_transition(
            "ciphertext_status",
            current.ciphertext_status,
            new_ciphertext,
            self._CIPHERTEXT_TRANSITIONS,
        )
        self._validate_transition(
            "storage_status",
            current.storage_status,
            new_storage,
            self._STORAGE_TRANSITIONS,
        )
        self._validate_transition(
            "commit_status",
            current.commit_status,
            new_commit,
            self._COMMIT_TRANSITIONS,
        )
        self._validate_cross_state_invariants(
            new_ciphertext,
            new_storage,
            new_commit,
        )

        updated = replace(
            current,
            ciphertext_status=new_ciphertext,
            storage_status=new_storage,
            commit_status=new_commit,
        )

        key = KeyCodec.pending_version_key(object_id, sequence)
        self._put_batch(
            batch,
            ColumnFamily.PENDING_VERSIONS,
            key,
            self._to_dict(updated),
        )
        return updated

    @staticmethod
    def _validate_optional_status(value, expected_type, field: str) -> None:
        if value is not None and not isinstance(value, expected_type):
            raise TypeError(f"{field} must be {expected_type.__name__} or None")

    @staticmethod
    def _validate_transition(field, current, target, transitions) -> None:
        if target not in transitions[current]:
            raise InvalidStateTransitionError(
                f"Invalid {field} transition: {current.value!r} -> {target.value!r}"
            )

    @staticmethod
    def _validate_cross_state_invariants(ciphertext, storage, commit) -> None:
        if (
            storage
            in {
                PendingStorageStatus.IN_PROGRESS,
                PendingStorageStatus.READY,
                PendingStorageStatus.UNRECOVERABLE,
            }
            and ciphertext is not CiphertextStatus.VERIFIED
        ):
            raise InvalidStateTransitionError(
                "Storage processing requires verified ciphertext"
            )

        if (
            storage is PendingStorageStatus.READY
            and ciphertext is not CiphertextStatus.VERIFIED
        ):
            raise InvalidStateTransitionError(
                "READY storage requires VERIFIED ciphertext"
            )

        if commit is PendingCommitStatus.COMMITTED and not (
            ciphertext is CiphertextStatus.VERIFIED
            and storage is PendingStorageStatus.READY
        ):
            raise InvalidStateTransitionError(
                "COMMITTED requires VERIFIED ciphertext and READY storage"
            )

        if (
            storage is PendingStorageStatus.UNRECOVERABLE
            and commit is PendingCommitStatus.COMMITTED
        ):
            raise InvalidStateTransitionError(
                "UNRECOVERABLE storage cannot be committed"
            )

    def _decode_record(
        self,
        data: dict,
        object_id: str,
        sequence: int,
    ) -> PendingVersion:
        try:
            pending = self._from_dict(data)
            if (
                pending.version.object_id != object_id
                or pending.version.sequence != sequence
            ):
                raise CorruptMetadataError(
                    "PendingVersion fields do not match storage key"
                )
            return pending
        except CorruptMetadataError:
            raise
        except Exception as exc:
            raise CorruptMetadataError("Invalid stored PendingVersion") from exc

    @staticmethod
    def _sequence_from_key(key: bytes, prefix: bytes) -> int:
        try:
            if not key.startswith(prefix) or len(key) != len(prefix) + 8:
                raise CorruptMetadataError("Invalid PendingVersion storage key")
            sequence, end = KeyCodec.decode_uint64(key, len(prefix))
            if end != len(key) or sequence < 1:
                raise CorruptMetadataError("Invalid PendingVersion storage key")
            return sequence
        except CorruptMetadataError:
            raise
        except Exception as exc:
            raise CorruptMetadataError(
                "Cannot decode PendingVersion storage key"
            ) from exc
