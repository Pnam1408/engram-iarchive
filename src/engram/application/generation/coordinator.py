from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass
from enum import StrEnum
import hashlib
from typing import Callable, Iterable, Protocol

from engram.application.generation.ports import GenerationBufferPort
from engram.metadata.database import MetadataDB
from engram.metadata.physical.models import Generation, GenerationStatus
from engram.metadata.pending.models import (
    IngestionReceiptStatus,
    PendingChunkPlacement,
    SubmissionIngestionReceipt,
)
from engram.processing.payload.format import encode_record
from engram.processing.artifacts import GenerationPayload
from engram.processing.artifacts import EncryptedChunk


class GenerationCoordinatorError(RuntimeError):
    """Base error for Generation coordination."""


class GenerationInvariantError(GenerationCoordinatorError):
    """Persisted metadata violates the single-OPEN-Generation invariant."""


class GenerationBufferMissingError(GenerationCoordinatorError):
    """A non-empty or already-manifested Generation has no local Buffer."""


class GenerationSealPendingError(GenerationCoordinatorError):
    """A sealed Buffer still needs GenerationManager to finish metadata sealing."""


class GenerationBufferUnavailableError(GenerationCoordinatorError):
    """The active Buffer is not safe to accept writes."""


class GenerationIngestionConflictError(GenerationCoordinatorError):
    """A retry conflicts with an existing receipt or chunk placement."""


class GenerationIngestionRecoveryError(GenerationCoordinatorError):
    """A PREPARED ingestion cannot be safely recovered from its Buffer."""


class GenerationBufferFactory(Protocol):
    """Factory for opening or creating a Buffer bound to one Generation."""

    def exists(self, generation_id: str) -> bool: ...
    def open(self, generation_id: str) -> GenerationBufferPort: ...


class GenerationRepositoryPort(Protocol):
    def list_open(self) -> tuple[Generation, ...]: ...
    def get(self, generation_id: str) -> Generation | None: ...


class GenerationLifecyclePort(Protocol):
    def create(self, generation: Generation, *, batch) -> None: ...
    def seal(
        self, generation_id: str, expected_updated_at: int, *, batch
    ) -> Generation: ...


class ManifestRepositoryPort(Protocol):
    def get(self, generation_id: str): ...


class SubmissionIngestionReceiptRepositoryPort(Protocol):
    def get(self, object_id: str, version_id: str) -> SubmissionIngestionReceipt | None: ...
    def put(self, receipt: SubmissionIngestionReceipt, batch) -> None: ...
    def update_status(self, object_id: str, version_id: str, *, status, accepted_at, batch): ...


class PendingChunkPlacementRepositoryPort(Protocol):
    def get(self, object_id: str, chunk_id: str) -> PendingChunkPlacement | None: ...
    def put(self, placement: PendingChunkPlacement, batch) -> None: ...


@dataclass(frozen=True, slots=True)
class GenerationIngestionResult:
    object_id: str
    version_id: str
    generation_id: str | None
    placements: tuple[PendingChunkPlacement, ...]
    appended_count: int
    duplicate_count: int
    already_accepted: bool


class CoordinatorState(StrEnum):
    UNINITIALIZED = "UNINITIALIZED"
    IDLE = "IDLE"
    ACTIVE = "ACTIVE"
    SEAL_PENDING = "SEAL_PENDING"


@dataclass(frozen=True, slots=True)
class ActiveGeneration:
    generation: Generation
    buffer: GenerationBufferPort


class GenerationCoordinator:
    """Coordinates the shared OPEN Generation and durable ingestion receipts.

    It does not know VersionDelta, manifest construction, erasure coding, or
    shard distribution. Its ingestion API owns the Buffer/receipt boundary.
    """

    def __init__(
        self,
        *,
        database: MetadataDB,
        generation_repository: GenerationRepositoryPort,
        lifecycle_service: GenerationLifecyclePort,
        buffer_factory: GenerationBufferFactory,
        data_shards: int,
        total_shards: int,
        manifest_repository: ManifestRepositoryPort,
        ingestion_receipt_repository: SubmissionIngestionReceiptRepositoryPort | None = None,
        pending_chunk_placement_repository: PendingChunkPlacementRepositoryPort | None = None,
        clock: Callable[[], int] | None = None,
        id_factory: Callable[[], str] | None = None,
    ) -> None:
        if database is None:
            raise TypeError("database is required")
        if generation_repository is None:
            raise TypeError("generation_repository is required")
        if lifecycle_service is None:
            raise TypeError("lifecycle_service is required")
        if buffer_factory is None:
            raise TypeError("buffer_factory is required")
        if manifest_repository is None:
            raise TypeError("manifest_repository is required")
        for name, value in (
            ("data_shards", data_shards),
            ("total_shards", total_shards),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        if total_shards < data_shards:
            raise ValueError("total_shards must be >= data_shards")

        self._db = database
        self._generations = generation_repository
        self._lifecycle = lifecycle_service
        self._buffers = buffer_factory
        self._manifests = manifest_repository
        self._ingestion_receipts = ingestion_receipt_repository
        self._pending_chunk_placements = pending_chunk_placement_repository
        self._data_shards = data_shards
        self._total_shards = total_shards
        self._clock = clock or (lambda: __import__("time").time_ns() // 1_000_000)
        self._id_factory = id_factory or (lambda: str(uuid.uuid4()))

        self._lock = threading.RLock()
        self._state = CoordinatorState.UNINITIALIZED
        self._active: ActiveGeneration | None = None
        self._seal_pending_id: str | None = None

    @property
    def state(self) -> CoordinatorState:
        with self._lock:
            return self._state

    @property
    def active_generation_id(self) -> str | None:
        with self._lock:
            return (
                None if self._active is None else self._active.generation.generation_id
            )

    @property
    def seal_pending_generation_id(self) -> str | None:
        with self._lock:
            return self._seal_pending_id

    def initialize(self) -> None:
        """Discover and recover the sole OPEN Generation, if one exists."""
        with self._lock:
            open_generations = self._generations.list_open()
            if len(open_generations) > 1:
                ids = sorted(item.generation_id for item in open_generations)
                raise GenerationInvariantError(
                    f"Expected at most one OPEN Generation, found {len(ids)}: {ids}"
                )

            self._active = None
            self._seal_pending_id = None
            if not open_generations:
                self._state = CoordinatorState.IDLE
                return

            generation = open_generations[0]
            buffer_exists = self._buffers.exists(generation.generation_id)
            manifest_exists = self._manifests.get(generation.generation_id) is not None

            if not buffer_exists:
                raise GenerationBufferMissingError(
                    "OPEN Generation has no local Buffer; refusing to recreate it "
                    "because the Buffer may previously have contained committed records"
                )
            buffer = self._buffers.open(generation.generation_id)

            if buffer.generation_id != generation.generation_id:
                raise GenerationInvariantError(
                    "Buffer factory returned a Buffer for another Generation"
                )

            if buffer.state.value == "RECOVERY_REQUIRED":
                buffer.recover()

            state_value = buffer.state.value
            if state_value == "CORRUPTED":
                raise GenerationBufferUnavailableError(
                    f"Buffer for Generation {generation.generation_id} is corrupted"
                )
            if state_value == "SEALED":
                self._seal_pending_id = generation.generation_id
                self._state = CoordinatorState.SEAL_PENDING
                return
            if manifest_exists:
                raise GenerationInvariantError(
                    "Persisted Manifest exists while its Buffer is still OPEN; "
                    "refusing further appends"
                )
            if state_value != "OPEN":
                raise GenerationBufferUnavailableError(
                    f"Unexpected Buffer state: {state_value}"
                )

            self._active = ActiveGeneration(generation, buffer)
            self._state = CoordinatorState.ACTIVE

    def get_or_create_open(self) -> ActiveGeneration:
        with self._lock:
            self._require_initialized()
            if self._state is CoordinatorState.SEAL_PENDING:
                raise GenerationSealPendingError(
                    f"Generation {self._seal_pending_id} has a sealed Buffer; "
                    "GenerationManager must resume sealing before new writes"
                )
            if self._active is not None:
                current = self._generations.get(self._active.generation.generation_id)
                if current is None or current.status is not GenerationStatus.OPEN:
                    raise GenerationInvariantError(
                        "Cached active Generation is no longer OPEN"
                    )
                self._active = ActiveGeneration(current, self._active.buffer)
                return self._active

            open_generations = self._generations.list_open()
            if len(open_generations) > 1:
                raise GenerationInvariantError("Multiple OPEN Generations detected")
            if open_generations:
                # Reuse the same recovery path rather than creating a second OPEN.
                self.initialize()
                if self._active is None:
                    raise GenerationSealPendingError(
                        "The discovered OPEN Generation requires seal recovery"
                    )
                return self._active

            now = self._clock()
            generation = Generation(
                generation_id=self._id_factory(),
                data_shards=self._data_shards,
                total_shards=self._total_shards,
                status=GenerationStatus.OPEN,
                created_at=now,
                updated_at=now,
            )
            # Create the empty Buffer first. If the process stops before metadata
            # commit, this leaves only an orphan empty directory, not an OPEN
            # Generation whose Buffer might be missing after data was appended.
            buffer = self._buffers.open(generation.generation_id)
            batch = self._db.batch()
            self._lifecycle.create(generation, batch=batch)
            batch.commit()

            self._active = ActiveGeneration(generation, buffer)
            self._state = CoordinatorState.ACTIVE
            return self._active

    def get_active_buffer_snapshot(self):
        """Return a verified snapshot of the current OPEN Buffer, if present.

        The returned snapshot is a read-only view. Callers must not access the
        Buffer instance directly or use this method for a seal-pending Buffer.
        """
        with self._lock:
            self._require_initialized()
            if self._state is CoordinatorState.SEAL_PENDING:
                return None
            if self._active is None:
                return None

            current = self._generations.get(self._active.generation.generation_id)
            if current is None or current.status is not GenerationStatus.OPEN:
                raise GenerationInvariantError(
                    "Cached active Generation is no longer OPEN"
                )
            self._active = ActiveGeneration(current, self._active.buffer)
            snapshot = self._active.buffer.get_snapshot()
            if snapshot.generation_id != current.generation_id:
                raise GenerationInvariantError(
                    "Active Buffer snapshot belongs to another Generation"
                )
            if snapshot.state != "OPEN":
                raise GenerationBufferUnavailableError(
                    "Active Generation Buffer is not OPEN"
                )
            return current, snapshot

    def accept_submission(
        self,
        *,
        object_id: str,
        version_id: str,
        fingerprint: bytes,
        chunks: tuple[EncryptedChunk, ...],
    ) -> GenerationIngestionResult:
        """Durably accept one submission without appending Object/Chunk twice.

        A PREPARED receipt reserves the Generation before append. If the process
        stops after the Buffer journal commit, retry inspects that exact Buffer
        and reconstructs PendingChunkPlacement metadata without appending again.
        """
        if self._ingestion_receipts is None or self._pending_chunk_placements is None:
            raise GenerationCoordinatorError(
                "Ingestion receipt and placement repositories are required"
            )
        if not isinstance(object_id, str) or not object_id:
            raise ValueError("object_id must be a non-empty string")
        if not isinstance(version_id, str) or not version_id:
            raise ValueError("version_id must be a non-empty string")
        if not isinstance(fingerprint, bytes) or len(fingerprint) != 32:
            raise ValueError("fingerprint must be a 32-byte SHA-256 digest")
        if not isinstance(chunks, tuple):
            raise TypeError("chunks must be a tuple")
        if any(not isinstance(chunk, EncryptedChunk) for chunk in chunks):
            raise TypeError("chunks must contain only EncryptedChunk values")
        if any(chunk.object_id != object_id for chunk in chunks):
            raise ValueError("all chunks must belong to object_id")

        chunk_ids = tuple(sorted(chunk.chunk_id for chunk in chunks))
        if len(chunk_ids) != len(set(chunk_ids)):
            raise ValueError("submission contains duplicate chunk identities")
        encoded = {
            chunk.chunk_id: encode_record(chunk)
            for chunk in chunks
        }
        expected = {
            chunk_id: (hashlib.sha256(raw).digest(), len(raw))
            for chunk_id, raw in encoded.items()
        }

        with self._lock:
            receipt = self._ingestion_receipts.get(object_id, version_id)
            if receipt is not None:
                if receipt.fingerprint != fingerprint or receipt.chunk_ids != chunk_ids:
                    raise GenerationIngestionConflictError(
                        "Submission retry differs from its persisted ingestion receipt"
                    )
                if receipt.status is IngestionReceiptStatus.ACCEPTED:
                    placements = self._load_and_validate_placements(
                        object_id, version_id, chunk_ids, expected
                    )
                    return GenerationIngestionResult(
                        object_id=object_id,
                        version_id=version_id,
                        generation_id=receipt.generation_id,
                        placements=placements,
                        appended_count=0,
                        duplicate_count=len(chunks),
                        already_accepted=True,
                    )
            else:
                existing = self._find_existing_placements(
                    object_id, version_id, chunks, expected
                )
                missing = tuple(
                    chunk for chunk in chunks if chunk.chunk_id not in existing
                )
                generation_id = None
                if missing:
                    active = self.get_or_create_open()
                    generation_id = active.generation.generation_id
                now = self._clock()
                receipt = SubmissionIngestionReceipt(
                    object_id=object_id,
                    version_id=version_id,
                    fingerprint=fingerprint,
                    chunk_ids=chunk_ids,
                    status=(
                        IngestionReceiptStatus.PREPARED
                        if missing
                        else IngestionReceiptStatus.ACCEPTED
                    ),
                    created_at=now,
                    accepted_at=None if missing else now,
                    generation_id=generation_id,
                )
                batch = self._db.batch()
                self._ingestion_receipts.put(receipt, batch=batch)
                if not missing:
                    # Existing placements already prove that every submitted
                    # chunk was accepted by an earlier ingestion.
                    batch.commit()
                    placements = self._load_and_validate_placements(
                        object_id, version_id, chunk_ids, expected
                    )
                    return GenerationIngestionResult(
                        object_id, version_id, None, placements, 0,
                        len(chunks), False
                    )
                batch.commit()

            # PREPARED receipt: use only its reserved Generation. Never silently
            # move a retry to the current active Generation.
            generation_id = receipt.generation_id
            if generation_id is None:
                raise GenerationIngestionRecoveryError(
                    "PREPARED receipt has no reserved Generation"
                )
            buffer = self._open_buffer_for_ingestion(generation_id)

            existing_placements = self._find_existing_placements(
                object_id, version_id, chunks, expected
            )
            missing = tuple(
                chunk for chunk in chunks if chunk.chunk_id not in existing_placements
            )
            buffer_records = {
                chunk.chunk_id: buffer.get_record(object_id, chunk.chunk_id)
                for chunk in missing
            }
            records = {
                chunk_id: record
                for chunk_id, record in buffer_records.items()
                if record is not None
            }
            chunks_to_append = tuple(
                chunk for chunk in missing if chunk.chunk_id not in records
            )

            appended_count = 0
            if chunks_to_append:
                if buffer.state.value != "OPEN":
                    raise GenerationIngestionRecoveryError(
                        "Reserved Buffer is sealed but still lacks unplaced records"
                    )
                append_result = buffer.append_batch(chunks_to_append)
                records.update(
                    (record.chunk_id, record) for record in append_result.records
                )
                appended_count = append_result.appended_count

            placements_to_write: list[PendingChunkPlacement] = []
            for chunk in missing:
                record = records.get(chunk.chunk_id)
                if record is None:
                    raise GenerationIngestionRecoveryError(
                        f"Cannot recover Buffer record for chunk {chunk.chunk_id}"
                    )
                expected_hash, expected_length = expected[chunk.chunk_id]
                if record.record_hash != expected_hash or record.length != expected_length:
                    raise GenerationIngestionConflictError(
                        f"Reserved Buffer record conflicts for chunk {chunk.chunk_id}"
                    )
                placements_to_write.append(
                    PendingChunkPlacement(
                        object_id=object_id,
                        chunk_id=chunk.chunk_id,
                        generation_id=generation_id,
                        record_id=record.record_id,
                        record_hash=record.record_hash,
                        record_length=record.length,
                        source_version_id=version_id,
                        created_at=self._clock(),
                    )
                )

            now = self._clock()
            batch = self._db.batch()
            for placement in placements_to_write:
                self._pending_chunk_placements.put(placement, batch=batch)
            self._ingestion_receipts.update_status(
                object_id,
                version_id,
                status=IngestionReceiptStatus.ACCEPTED,
                accepted_at=now,
                batch=batch,
            )
            batch.commit()

            placements = self._load_and_validate_placements(
                object_id, version_id, chunk_ids, expected
            )
            return GenerationIngestionResult(
                object_id=object_id,
                version_id=version_id,
                generation_id=generation_id,
                placements=placements,
                appended_count=appended_count,
                duplicate_count=len(chunks) - appended_count,
                already_accepted=False,
            )

    def _find_existing_placements(
        self, object_id: str, version_id: str, chunks: tuple[EncryptedChunk, ...],
        expected: dict[str, tuple[bytes, int]],
    ) -> dict[str, PendingChunkPlacement]:
        found: dict[str, PendingChunkPlacement] = {}
        for chunk in chunks:
            placement = self._pending_chunk_placements.get(object_id, chunk.chunk_id)
            if placement is None:
                continue
            record_hash, record_length = expected[chunk.chunk_id]
            if placement.record_hash != record_hash or placement.record_length != record_length:
                raise GenerationIngestionConflictError(
                    f"Existing placement conflicts for chunk {chunk.chunk_id}"
                )
            found[chunk.chunk_id] = placement
        return found

    def _load_and_validate_placements(
        self, object_id: str, version_id: str, chunk_ids: tuple[str, ...],
        expected: dict[str, tuple[bytes, int]],
    ) -> tuple[PendingChunkPlacement, ...]:
        placements: list[PendingChunkPlacement] = []
        for chunk_id in chunk_ids:
            placement = self._pending_chunk_placements.get(object_id, chunk_id)
            if placement is None:
                raise GenerationIngestionRecoveryError(
                    f"Accepted receipt is missing placement for chunk {chunk_id}"
                )
            record_hash, record_length = expected[chunk_id]
            if placement.record_hash != record_hash or placement.record_length != record_length:
                raise GenerationIngestionConflictError(
                    f"Accepted placement conflicts for chunk {chunk_id}"
                )
            placements.append(placement)
        return tuple(placements)

    def _open_buffer_for_ingestion(self, generation_id: str) -> GenerationBufferPort:
        if not self._buffers.exists(generation_id):
            raise GenerationBufferMissingError(
                f"Reserved Generation {generation_id} has no local Buffer"
            )
        buffer = self._buffers.open(generation_id)
        if buffer.generation_id != generation_id:
            raise GenerationInvariantError("Buffer factory returned another Generation")
        if buffer.state.value == "RECOVERY_REQUIRED":
            buffer.recover()
        if buffer.state.value not in {"OPEN", "SEALED"}:
            raise GenerationBufferUnavailableError(
                f"Reserved Buffer is not readable: {buffer.state.value}"
            )
        return buffer

    def accept_verified_chunks(self, chunks: Iterable[EncryptedChunk]):
        """Append an already-verified chunk batch to the shared active Buffer."""
        with self._lock:
            active = self.get_or_create_open()
            if active.buffer.state.value != "OPEN":
                raise GenerationBufferUnavailableError(
                    "The active Generation Buffer is not OPEN"
                )
            result = active.buffer.append_batch(chunks)
            return result

    def seal_buffer(self, generation_id: str):
        """Freeze the Buffer; GenerationManager then persists Manifest and seals metadata."""
        with self._lock:
            self._require_initialized()
            if self._state is CoordinatorState.SEAL_PENDING:
                if self._seal_pending_id != generation_id:
                    raise GenerationInvariantError("Another Generation is seal-pending")
                buffer = self._buffers.open(generation_id)
                if buffer.state.value != "SEALED":
                    raise GenerationInvariantError(
                        "Seal-pending Generation does not have a SEALED Buffer"
                    )
                return buffer.get_snapshot()
            if (
                self._active is None
                or self._active.generation.generation_id != generation_id
            ):
                raise GenerationInvariantError(
                    "Generation is not the active OPEN Generation"
                )
            snapshot = self._active.buffer.seal()
            self._seal_pending_id = generation_id
            self._active = None
            self._state = CoordinatorState.SEAL_PENDING
            return snapshot

    def get_sealed_buffer_snapshot(self, generation_id: str):
        """Read a sealed Buffer snapshot for an already-SEALED Generation.

        This supports recovery when metadata sealing committed but the process
        stopped before the caller completed its in-memory coordinator state.
        """
        with self._lock:
            self._require_initialized()
            generation = self._generations.get(generation_id)
            if generation is None or generation.status is not GenerationStatus.SEALED:
                raise GenerationInvariantError(
                    "A sealed Buffer snapshot can only be read for a SEALED Generation"
                )
            if not self._buffers.exists(generation_id):
                raise GenerationBufferMissingError(
                    f"SEALED Generation {generation_id} has no local Buffer"
                )
            buffer = self._buffers.open(generation_id)
            if buffer.state.value != "SEALED":
                raise GenerationBufferUnavailableError(
                    "Metadata is SEALED but its local Buffer is not SEALED"
                )
            return buffer.get_snapshot()

    def read_sealed_buffer_payload(self, generation_id: str) -> GenerationPayload:
        """Read the immutable payload for a sealed or encoding Generation.

        The Buffer remains owned by the Coordinator/Factory; callers receive
        only the validated processing artifact. This also supports retry after
        a crash that left lifecycle metadata in ENCODING.
        """
        with self._lock:
            self._require_initialized()
            generation = self._generations.get(generation_id)
            if generation is None or generation.status not in {
                GenerationStatus.SEALED,
                GenerationStatus.ENCODING,
                GenerationStatus.ENCODED,
            }:
                raise GenerationInvariantError(
                    "Payload can only be read after the Generation is sealed"
                )
            if not self._buffers.exists(generation_id):
                raise GenerationBufferMissingError(
                    f"Generation {generation_id} has no local Buffer"
                )
            buffer = self._buffers.open(generation_id)
            if buffer.state.value != "SEALED":
                raise GenerationBufferUnavailableError(
                    "Generation metadata is sealed but its Buffer is not SEALED"
                )
            payload = buffer.read_payload()
            if not isinstance(payload, GenerationPayload):
                raise GenerationBufferUnavailableError(
                    "Buffer returned an invalid GenerationPayload artifact"
                )
            return payload

    def complete_seal(self, generation_id: str) -> None:
        """Called by GenerationManager after Generation metadata is durably SEALED."""
        with self._lock:
            self._require_initialized()
            if self._state is not CoordinatorState.SEAL_PENDING:
                raise GenerationInvariantError(
                    "No Generation is waiting for seal completion"
                )
            if self._seal_pending_id != generation_id:
                raise GenerationInvariantError(
                    "Seal completion targets another Generation"
                )
            generation = self._generations.get(generation_id)
            if generation is None or generation.status is not GenerationStatus.SEALED:
                raise GenerationInvariantError(
                    "Generation metadata must be durably SEALED before completion"
                )
            self._seal_pending_id = None
            self._state = CoordinatorState.IDLE

    def _require_initialized(self) -> None:
        if self._state is CoordinatorState.UNINITIALIZED:
            raise GenerationCoordinatorError(
                "GenerationCoordinator.initialize() must be called before use"
            )
