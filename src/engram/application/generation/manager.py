"""Application orchestration for finalizing a Generation Manifest."""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass
from typing import Callable

from engram.processing.artifacts import EncodedShardSet, GenerationPayload
from engram.processing.contracts import ErasureCodingConfig, ErasureEncoder
from engram.processing.storage import StorageProcessor
from engram.processing.exceptions import InvalidArtifactError, StorageError, StorageNotFoundError
from engram.processing.storage.models import StoredShardSet

from engram.commitment.generation import GenerationCommitmentService
from engram.commitment.shard_merkle import ShardCommitment, ShardCommitmentService
from engram.metadata.database import MetadataDB
from engram.metadata.physical.models import (
    ChunkPlacement,
    Generation,
    GenerationManifest,
    GenerationManifestEntry,
    GenerationShard,
    GenerationStatus,
)
from engram.metadata.physical.services.chunk_placement import ChunkPlacementService
from engram.metadata.physical.services.generation_shard import (
    GenerationShardService,
    GenerationShardSet,
)
from engram.metadata.physical.services.shard_commitment_metadata import (
    GenerationShardCommitmentBundle,
    ShardCommitmentMetadataService,
)
from engram.metadata.physical.services.generation_manifest import (
    GenerationManifestBundle,
    GenerationManifestService,
)

from .coordinator import CoordinatorState, GenerationCoordinator


class GenerationManagerError(RuntimeError):
    """Base error for GenerationManager operations."""


class GenerationNotFoundError(GenerationManagerError):
    pass


class GenerationStateError(GenerationManagerError):
    pass


class GenerationBufferIntegrityError(GenerationManagerError):
    pass


class GenerationManifestConflictError(GenerationManagerError):
    pass


class GenerationEncodingIntegrityError(GenerationManagerError):
    pass


class GenerationShardCommitmentIntegrityError(GenerationManagerError):
    pass


@dataclass(frozen=True, slots=True)
class GenerationEncodingResult:
    generation: Generation
    encoded_shards: EncodedShardSet
    stored_shards: StoredShardSet | None
    shard_metadata: GenerationShardSet
    already_encoded: bool


@dataclass(frozen=True, slots=True)
class GenerationShardCommitmentResult:
    generation: Generation
    commitment: ShardCommitment
    metadata: GenerationShardCommitmentBundle
    already_registered: bool


@dataclass(frozen=True, slots=True)
class GenerationManifestFinalizationResult:
    generation: Generation
    bundle: GenerationManifestBundle
    placements_created: int
    already_finalized: bool


class GenerationManager:
    """Coordinates Buffer finalization and immutable Manifest metadata.

    The Manager finalizes immutable Manifest metadata, coordinates erasure
    encoding/local storage, and persists Generation-level shard commitments.
    Shard distribution and storage receipts remain separate workflow stages.
    """

    def __init__(
        self,
        *,
        database: MetadataDB,
        coordinator: GenerationCoordinator,
        generation_repository,
        lifecycle_service,
        manifest_service: GenerationManifestService,
        commitment_service: GenerationCommitmentService,
        chunk_placement_service: ChunkPlacementService,
        erasure_encoder: ErasureEncoder | None = None,
        storage_processor: StorageProcessor | None = None,
        shard_service: GenerationShardService | None = None,
        shard_commitment_service: ShardCommitmentService | None = None,
        shard_commitment_metadata_service: ShardCommitmentMetadataService | None = None,
        clock: Callable[[], int] | None = None,
    ) -> None:
        dependencies = (
            ("database", database),
            ("coordinator", coordinator),
            ("generation_repository", generation_repository),
            ("lifecycle_service", lifecycle_service),
            ("manifest_service", manifest_service),
            ("commitment_service", commitment_service),
            ("chunk_placement_service", chunk_placement_service),
        )
        for name, value in dependencies:
            if value is None:
                raise TypeError(f"{name} is required")

        self._db = database
        self._coordinator = coordinator
        self._generations = generation_repository
        self._lifecycle = lifecycle_service
        self._manifests = manifest_service
        self._commitments = commitment_service
        self._placements = chunk_placement_service
        self._encoder = erasure_encoder
        self._storage = storage_processor
        self._shards = shard_service
        self._shard_commitment_builder = shard_commitment_service
        self._shard_commitment_metadata = shard_commitment_metadata_service
        self._clock = clock or (lambda: time.time_ns() // 1_000_000)
        self._lock = threading.RLock()

    def finalize_manifest(
        self, generation_id: str
    ) -> GenerationManifestFinalizationResult:
        """Seal the Buffer, persist Manifest + ChunkPlacements, then seal metadata.

        Manifest/entry/placement writes share one metadata batch. The lifecycle
        transition is intentionally committed in a second batch because
        GenerationLifecycleService.seal() reads the persisted Manifest and
        entries from repositories.
        """
        with self._lock:
            generation = self._generations.get(generation_id)
            if generation is None:
                raise GenerationNotFoundError(generation_id)

            if generation.status is GenerationStatus.OPEN:
                snapshot = self._coordinator.seal_buffer(generation_id)
            elif generation.status is GenerationStatus.SEALED:
                snapshot = self._coordinator.get_sealed_buffer_snapshot(generation_id)
            else:
                raise GenerationStateError(
                    f"Cannot finalize Manifest for Generation in state "
                    f"{generation.status.value!r}"
                )

            self._validate_snapshot(generation, snapshot)
            entries = self._build_entries(generation, snapshot.records)
            bundle = self._build_bundle(generation, snapshot, entries)

            persisted = self._manifests.get_bundle(generation_id)
            placements_created = 0
            already_finalized = persisted is not None

            if persisted is None:
                placements_created = self._persist_manifest_and_placements(
                    bundle=bundle,
                )
                # Read-after-write makes the transaction boundary explicit and
                # ensures lifecycle sealing only follows durable metadata.
                persisted = self._manifests.get_bundle(generation_id)
                if persisted is None:
                    raise GenerationManagerError(
                        "Manifest transaction committed but the bundle is not readable"
                    )
                self._placements.validate_generation(generation_id)
            else:
                self._validate_existing_bundle(bundle, persisted)
                self._placements.validate_generation(generation_id)

            # Even for a previously persisted Manifest, verify the root again
            # against the current Generation and the authoritative Buffer view.
            if not self._commitments.verify_manifest(
                generation=generation,
                manifest=persisted.manifest,
                entries=persisted.entries,
            ):
                raise GenerationManifestConflictError(
                    "Persisted Manifest root does not match its entries"
                )

            if generation.status is GenerationStatus.OPEN:
                batch = self._db.batch()
                self._lifecycle.seal(
                    generation_id,
                    generation.updated_at,
                    batch=batch,
                )
                batch.commit()
                generation = self._generations.get(generation_id)
                if generation is None or generation.status is not GenerationStatus.SEALED:
                    raise GenerationManagerError(
                        "Generation lifecycle seal did not persist SEALED status"
                    )

            if self._coordinator.state is CoordinatorState.SEAL_PENDING:
                self._coordinator.complete_seal(generation_id)

            return GenerationManifestFinalizationResult(
                generation=generation,
                bundle=persisted,
                placements_created=placements_created,
                already_finalized=already_finalized,
            )

    def encode_generation(self, generation_id: str) -> GenerationEncodingResult:
        """Encode and locally persist every shard for a SEALED Generation.

        The lifecycle transition to ENCODING is committed before expensive work.
        A failed encode/store leaves ENCODING so the operation can be retried.
        Shard metadata is committed only after the complete shard set is stored;
        ENCODED is committed only after that metadata is durable.
        """
        with self._lock:
            self._require_encoding_dependencies()
            generation = self._generations.get(generation_id)
            if generation is None:
                raise GenerationNotFoundError(generation_id)
            if generation.status not in {
                GenerationStatus.SEALED,
                GenerationStatus.ENCODING,
                GenerationStatus.ENCODED,
            }:
                raise GenerationStateError(
                    f"Cannot encode Generation in state {generation.status.value!r}"
                )

            was_already_encoded = generation.status is GenerationStatus.ENCODED

            if generation.status is GenerationStatus.SEALED:
                batch = self._db.batch()
                self._lifecycle.start_encoding(
                    generation_id, generation.updated_at, batch=batch
                )
                batch.commit()
                generation = self._generations.get(generation_id)
                if generation is None or generation.status is not GenerationStatus.ENCODING:
                    raise GenerationManagerError(
                        "Generation lifecycle transition to ENCODING did not persist"
                    )

            payload = self._coordinator.read_sealed_buffer_payload(generation_id)
            self._validate_encoding_payload(generation, payload)
            manifest_bundle = self._manifests.get_bundle(generation_id)
            if manifest_bundle is None:
                raise GenerationEncodingIntegrityError(
                    "Cannot encode a Generation without its persisted Manifest"
                )
            self._validate_payload_against_manifest(payload, manifest_bundle)
            existing = self._shards.get_shard_set(generation_id)
            encoded: EncodedShardSet | None = None
            stored: StoredShardSet | None = None

            # ENCODED is a durable claim: recover the exact local artifacts
            # from storage and verify them against GenerationShard metadata.
            # Do not silently re-encode if an artifact is missing or corrupt.
            if generation.status is GenerationStatus.ENCODED:
                if existing is None:
                    raise GenerationEncodingIntegrityError(
                        "ENCODED Generation is missing persisted GenerationShard metadata"
                    )
                try:
                    encoded, stored = self._load_persisted_shards(
                        generation, payload, existing
                    )
                except StorageNotFoundError as exc:
                    raise GenerationEncodingIntegrityError(
                        "ENCODED Generation is missing a locally persisted shard"
                    ) from exc

            # An interrupted ENCODING attempt may have completed the local
            # writes and metadata commit but crashed before ENCODED was saved.
            # Reuse that complete set; if any object is simply absent, retry
            # encoding and idempotent storage. Hash/size conflicts fail closed.
            elif existing is not None:
                try:
                    encoded, stored = self._load_persisted_shards(
                        generation, payload, existing
                    )
                except StorageNotFoundError:
                    encoded = None
                    stored = None

            if encoded is None or stored is None:
                config = ErasureCodingConfig(
                    data_shards=generation.data_shards,
                    total_shards=generation.total_shards,
                )
                encoded = self._encoder.encode(payload, config=config)
                self._validate_encoded_shards(generation, payload, encoded)

                if existing is not None:
                    self._validate_existing_shards(encoded, existing)

                stored = self._storage.store(generation_id, encoded)
                self._validate_stored_shards(generation, encoded, stored)

            if existing is None:
                metadata = self._build_shard_metadata(generation_id, encoded)
                batch = self._db.batch()
                self._shards.register_shards(
                    generation_id, metadata, batch=batch
                )
                batch.commit()
                existing = self._shards.get_shard_set(generation_id)
                if existing is None:
                    raise GenerationManagerError(
                        "Shard metadata committed but is not readable"
                    )
                self._validate_existing_shards(encoded, existing)

            if generation.status is GenerationStatus.ENCODING:
                current = self._generations.get(generation_id)
                if current is None or current.status is not GenerationStatus.ENCODING:
                    raise GenerationStateError(
                        "Generation state changed while erasure encoding was running"
                    )
                batch = self._db.batch()
                self._lifecycle.mark_encoded(
                    generation_id, current.updated_at, batch=batch
                )
                batch.commit()
                generation = self._generations.get(generation_id)
                if generation is None or generation.status is not GenerationStatus.ENCODED:
                    raise GenerationManagerError(
                        "Generation lifecycle transition to ENCODED did not persist"
                    )
            else:
                generation = self._generations.get(generation_id)
                if generation is None or generation.status is not GenerationStatus.ENCODED:
                    raise GenerationStateError("Generation is not ENCODED")

            return GenerationEncodingResult(
                generation=generation,
                encoded_shards=encoded,
                stored_shards=stored,
                shard_metadata=existing,
                already_encoded=was_already_encoded,
            )

    def commit_shards(
        self,
        generation_id: str,
        *,
        encoding: GenerationEncodingResult,
    ) -> GenerationShardCommitmentResult:
        """Build and persist shard commitments from a completed encoding result.

        This method deliberately does not invoke ``encode_generation``. The
        caller must supply the result of a successful encoding operation for
        this Generation. The result is checked against the current Generation,
        persisted GenerationShard metadata, and local storage receipt metadata
        before any commitment is registered.

        Metadata writes are committed atomically; an existing exact commitment
        is accepted as an idempotent retry, while partial/conflicting metadata
        fails closed.
        """
        with self._lock:
            self._require_shard_commitment_dependencies()
            if not isinstance(encoding, GenerationEncodingResult):
                raise TypeError("encoding must be a GenerationEncodingResult")
            if encoding.generation.generation_id != generation_id:
                raise GenerationShardCommitmentIntegrityError(
                    "Encoding result belongs to a different Generation"
                )

            generation = self._generations.get(generation_id)
            if generation is None:
                raise GenerationNotFoundError(generation_id)
            if generation.status is not GenerationStatus.ENCODED:
                raise GenerationStateError(
                    "Shard commitment requires Generation ENCODED"
                )
            if encoding.generation.status is not GenerationStatus.ENCODED:
                raise GenerationStateError(
                    "Supplied encoding result was not produced for an ENCODED Generation"
                )
            if encoding.stored_shards is None:
                raise GenerationShardCommitmentIntegrityError(
                    "Shard commitment requires locally persisted encoded shards"
                )

            self._validate_stored_shards(
                generation,
                encoding.encoded_shards,
                encoding.stored_shards,
            )
            persisted_shards = self._shards.get_shard_set(generation_id)
            if persisted_shards is None:
                raise GenerationShardCommitmentIntegrityError(
                    "GenerationShard metadata is missing"
                )
            self._validate_existing_shards(
                encoding.encoded_shards,
                persisted_shards,
            )
            if encoding.shard_metadata != persisted_shards:
                raise GenerationShardCommitmentIntegrityError(
                    "Encoding result shard metadata differs from persisted metadata"
                )

            ordered = tuple(sorted(encoding.encoded_shards.shards, key=lambda item: item.index))
            expected_indices = tuple(range(generation.total_shards))
            if tuple(item.index for item in ordered) != expected_indices:
                raise GenerationShardCommitmentIntegrityError(
                    "Encoded shard indices are incomplete or unordered"
                )
            if len(encoding.shard_metadata.shards) != generation.total_shards:
                raise GenerationShardCommitmentIntegrityError(
                    "GenerationShard metadata is incomplete"
                )
            for encoded_shard, metadata_shard in zip(ordered, encoding.shard_metadata.shards):
                if (
                    metadata_shard.generation_id != generation_id
                    or metadata_shard.shard_index != encoded_shard.index
                    or metadata_shard.shard_size != len(encoded_shard.data)
                    or metadata_shard.shard_hash != bytes.fromhex(encoded_shard.sha256)
                ):
                    raise GenerationShardCommitmentIntegrityError(
                        f"Shard {encoded_shard.index} differs from persisted GenerationShard metadata"
                    )

            commitment = self._shard_commitment_builder.build(
                tuple(shard.data for shard in ordered)
            )
            existing = self._shard_commitment_metadata.get_bundle(generation_id)
            existing_roots = self._shard_commitment_metadata.list_shard_roots(generation_id)
            already_registered = existing is not None

            if existing is None and existing_roots:
                raise GenerationShardCommitmentIntegrityError(
                    "Partial shard commitment metadata exists without its commitment record"
                )

            if existing is None:
                batch = self._db.batch()
                self._shard_commitment_metadata.register(
                    generation_id,
                    commitment,
                    batch=batch,
                )
                batch.commit()
                existing = self._shard_commitment_metadata.get_bundle(generation_id)
                if existing is None:
                    raise GenerationManagerError(
                        "Shard commitment transaction committed but is not readable"
                    )
            else:
                self._validate_shard_commitment_bundle(generation, commitment, existing)

            # Validate the newly persisted bundle structurally and against the
            # recomputed cryptographic roots, not merely its record counts.
            self._shard_commitment_metadata.validate(generation_id)
            self._validate_shard_commitment_bundle(generation, commitment, existing)
            return GenerationShardCommitmentResult(
                generation=generation,
                commitment=commitment,
                metadata=existing,
                already_registered=already_registered,
            )

    def _require_shard_commitment_dependencies(self) -> None:
        missing = [
            name for name, value in (
                ("shard_commitment_service", self._shard_commitment_builder),
                ("shard_commitment_metadata_service", self._shard_commitment_metadata),
            ) if value is None
        ]
        if missing:
            raise GenerationManagerError(
                "Shard commitment dependencies are not configured: " + ", ".join(missing)
            )

    @staticmethod
    def _validate_shard_commitment_bundle(
        generation: Generation,
        expected: ShardCommitment,
        actual: GenerationShardCommitmentBundle,
    ) -> None:
        record = actual.commitment
        roots = tuple(entry.shard_root for entry in actual.entries)
        expected_roots = tuple(root.to_bytes(32, "big") for root in expected.shard_roots)
        expected_global_root = expected.global_root.to_bytes(32, "big")
        if (
            record.generation_id != generation.generation_id
            or record.shard_count != generation.total_shards
            or record.global_root != expected_global_root
            or tuple(entry.shard_index for entry in actual.entries) != tuple(range(generation.total_shards))
            or roots != expected_roots
        ):
            raise GenerationShardCommitmentIntegrityError(
                "Persisted shard commitment differs from the recomputed shard bytes"
            )

    def _require_encoding_dependencies(self) -> None:
        missing = [
            name
            for name, value in (
                ("erasure_encoder", self._encoder),
                ("storage_processor", self._storage),
                ("shard_service", self._shards),
            )
            if value is None
        ]
        if missing:
            raise GenerationManagerError(
                "Erasure encoding dependencies are not configured: " + ", ".join(missing)
            )

    @staticmethod
    def _validate_encoding_payload(
        generation: Generation, payload: GenerationPayload
    ) -> None:
        if not isinstance(payload, GenerationPayload):
            raise GenerationEncodingIntegrityError(
                "Coordinator returned an invalid GenerationPayload"
            )
        if not payload.data or not payload.records:
            raise GenerationEncodingIntegrityError(
                "Cannot encode an empty Generation payload"
            )

    @staticmethod
    def _validate_payload_against_manifest(
        payload: GenerationPayload, bundle: GenerationManifestBundle
    ) -> None:
        manifest = bundle.manifest
        if (
            len(payload.data) != manifest.payload_size
            or len(payload.records) != manifest.entry_count
        ):
            raise GenerationEncodingIntegrityError(
                "Sealed payload dimensions do not match the persisted Manifest"
            )
        for record, entry in zip(payload.records, bundle.entries):
            if (
                record.record_index < 0
                or record.object_id != entry.object_id
                or record.chunk_id != entry.chunk_id
                or record.offset != entry.offset
                or record.length != entry.length
                or record.record_hash != entry.record_hash
            ):
                raise GenerationEncodingIntegrityError(
                    "Sealed payload record mapping conflicts with Manifest entries"
                )

    def _load_persisted_shards(
        self,
        generation: Generation,
        payload: GenerationPayload,
        metadata: GenerationShardSet,
    ) -> tuple[EncodedShardSet, StoredShardSet]:
        if metadata.generation_id != generation.generation_id:
            raise GenerationEncodingIntegrityError(
                "Persisted GenerationShard metadata belongs to another Generation"
            )
        expected = tuple(
            (shard.shard_index, shard.shard_size, shard.shard_hash.hex())
            for shard in metadata.shards
        )
        try:
            encoded, stored = self._storage.load(
                generation.generation_id,
                original_size=len(payload.data),
                data_shards=generation.data_shards,
                total_shards=generation.total_shards,
                expected_shards=expected,
            )
        except StorageNotFoundError:
            raise
        except (StorageError, InvalidArtifactError) as exc:
            raise GenerationEncodingIntegrityError(
                "Persisted encoded shard set failed recovery validation"
            ) from exc

        self._validate_encoded_shards(generation, payload, encoded)
        self._validate_stored_shards(generation, encoded, stored)
        self._validate_existing_shards(encoded, metadata)
        return encoded, stored

    @staticmethod
    def _validate_encoded_shards(
        generation: Generation,
        payload: GenerationPayload,
        encoded: EncodedShardSet,
    ) -> None:
        if not isinstance(encoded, EncodedShardSet):
            raise GenerationEncodingIntegrityError(
                "Erasure encoder returned an invalid EncodedShardSet"
            )
        if (
            encoded.original_size != len(payload.data)
            or encoded.data_shards != generation.data_shards
            or encoded.total_shards != generation.total_shards
            or len(encoded.shards) != generation.total_shards
        ):
            raise GenerationEncodingIntegrityError(
                "EncodedShardSet parameters do not match Generation and payload"
            )

    @staticmethod
    def _validate_stored_shards(
        generation: Generation,
        encoded: EncodedShardSet,
        stored: StoredShardSet,
    ) -> None:
        if not isinstance(stored, StoredShardSet):
            raise GenerationEncodingIntegrityError(
                "StorageProcessor returned an invalid StoredShardSet"
            )
        if (
            stored.generation_id != generation.generation_id
            or stored.original_size != encoded.original_size
            or stored.data_shards != encoded.data_shards
            or stored.total_shards != encoded.total_shards
        ):
            raise GenerationEncodingIntegrityError(
                "StoredShardSet metadata does not match encoded Generation"
            )
        for encoded_shard, stored_shard in zip(encoded.shards, stored.shards):
            if (
                stored_shard.shard_index != encoded_shard.index
                or stored_shard.size != len(encoded_shard.data)
                or stored_shard.sha256 != encoded_shard.sha256
            ):
                raise GenerationEncodingIntegrityError(
                    f"Stored shard {encoded_shard.index} does not match encoded bytes"
                )

    @staticmethod
    def _build_shard_metadata(
        generation_id: str, encoded: EncodedShardSet
    ) -> tuple[GenerationShard, ...]:
        return tuple(
            GenerationShard(
                generation_id=generation_id,
                shard_index=shard.index,
                shard_size=len(shard.data),
                shard_hash=bytes.fromhex(shard.sha256),
            )
            for shard in encoded.shards
        )

    @staticmethod
    def _validate_existing_shards(
        encoded: EncodedShardSet, existing: GenerationShardSet
    ) -> None:
        if len(existing.shards) != len(encoded.shards):
            raise GenerationEncodingIntegrityError(
                "Persisted shard metadata has an unexpected shard count"
            )
        for encoded_shard, metadata in zip(encoded.shards, existing.shards):
            if (
                metadata.shard_index != encoded_shard.index
                or metadata.shard_size != len(encoded_shard.data)
                or metadata.shard_hash != bytes.fromhex(encoded_shard.sha256)
            ):
                raise GenerationEncodingIntegrityError(
                    f"Persisted metadata for shard {encoded_shard.index} conflicts with re-encoding"
                )

    def _persist_manifest_and_placements(
        self,
        *,
        bundle: GenerationManifestBundle,
    ) -> int:
        batch = self._db.batch()
        self._manifests.register(
            bundle.manifest,
            bundle.entries,
            batch=batch,
        )

        now = self._clock()
        if isinstance(now, bool) or not isinstance(now, int) or now < 0:
            raise ValueError("clock must return a non-negative integer timestamp")

        placements_created = 0
        for entry in bundle.entries:
            # Resolve the logical identity first. This makes retries independent
            # of the randomly generated placement_id and avoids UUIDv5.
            existing = self._placements.get_for_chunk_in_generation(
                entry.object_id,
                entry.chunk_id,
                entry.generation_id,
            )
            if existing is not None:
                if (
                    existing.object_id != entry.object_id
                    or existing.chunk_id != entry.chunk_id
                    or existing.generation_id != entry.generation_id
                    or existing.record_id != entry.record_id
                ):
                    raise GenerationManifestConflictError(
                        "An existing ChunkPlacement conflicts with the Manifest Entry"
                    )
                # Exact logical mapping already exists; preserve its UUIDv4 ID.
                continue

            placement = ChunkPlacement(
                placement_id=str(uuid.uuid4()),
                object_id=entry.object_id,
                chunk_id=entry.chunk_id,
                generation_id=entry.generation_id,
                record_id=entry.record_id,
                created_at=now,
            )
            self._placements.register(placement, entry, batch=batch)
            placements_created += 1

        batch.commit()
        return placements_created

    def _build_bundle(
        self,
        generation: Generation,
        snapshot,
        entries: tuple[GenerationManifestEntry, ...],
    ) -> GenerationManifestBundle:
        provisional = GenerationManifest(
            generation_id=generation.generation_id,
            entry_count=len(entries),
            payload_size=snapshot.payload_size,
            manifest_root=bytes(32),
            created_at=self._timestamp(),
        )
        try:
            provisional.validate_entries(entries)
            root = self._commitments.compute_manifest_root(
                generation=generation,
                manifest=provisional,
                entries=entries,
            )
            manifest = GenerationManifest(
                generation_id=provisional.generation_id,
                entry_count=provisional.entry_count,
                payload_size=provisional.payload_size,
                manifest_root=root,
                created_at=provisional.created_at,
            )
            ordered = manifest.validate_entries(entries)
        except (TypeError, ValueError) as exc:
            raise GenerationBufferIntegrityError(
                "Cannot construct a valid Manifest from the sealed Buffer snapshot"
            ) from exc
        return GenerationManifestBundle(manifest, ordered)

    @staticmethod
    def _build_entries(generation: Generation, records) -> tuple[GenerationManifestEntry, ...]:
        entries = tuple(
            GenerationManifestEntry(
                generation_id=record.generation_id,
                record_id=record.record_id,
                object_id=record.object_id,
                chunk_id=record.chunk_id,
                offset=record.offset,
                length=record.length,
                record_hash=record.record_hash,
            )
            for record in records
        )
        if any(entry.generation_id != generation.generation_id for entry in entries):
            raise GenerationBufferIntegrityError(
                "Buffer snapshot contains a record for another Generation"
            )
        return entries

    @staticmethod
    def _validate_snapshot(generation: Generation, snapshot) -> None:
        state = getattr(snapshot.state, "value", snapshot.state)
        if snapshot.generation_id != generation.generation_id:
            raise GenerationBufferIntegrityError(
                "Buffer snapshot belongs to another Generation"
            )
        if state != "SEALED":
            raise GenerationBufferIntegrityError(
                f"Expected a SEALED Buffer snapshot, received {state!r}"
            )
        if snapshot.entry_count <= 0 or snapshot.payload_size <= 0:
            raise GenerationBufferIntegrityError(
                "An empty Generation cannot be finalized"
            )
        if snapshot.entry_count != len(snapshot.records):
            raise GenerationBufferIntegrityError(
                "Buffer snapshot entry_count does not match its records"
            )

    @staticmethod
    def _validate_existing_bundle(
        expected: GenerationManifestBundle,
        persisted: GenerationManifestBundle,
    ) -> None:
        left = persisted.manifest
        right = expected.manifest
        # created_at is audit metadata and is intentionally excluded from the
        # Generation commitment; a retry naturally observes a later clock value.
        if (
            left.generation_id != right.generation_id
            or left.entry_count != right.entry_count
            or left.payload_size != right.payload_size
            or left.manifest_root != right.manifest_root
            or persisted.entries != expected.entries
        ):
            raise GenerationManifestConflictError(
                "Persisted Manifest differs from the sealed Buffer contents"
            )

    def _timestamp(self) -> int:
        value = self._clock()
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("clock must return a non-negative integer timestamp")
        return value

