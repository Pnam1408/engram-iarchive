"""Application service coordinating shard distribution to storage nodes.

The service owns orchestration only. Metadata batches are committed by the
metadata adapters, storage bytes are persisted by StorageNodeClient, and
challenge/receipt cryptography is delegated to the configured issuer/verifier.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable
from uuid import uuid4

from engram.challenge.models import StorageChallengeEnvelope
from engram.metadata.physical.models import (
    GenerationStatus,
    PlacementStatus,
    ShardPlacement,
)
from engram.processing.storage.nodes.models import StoreShardRequest

from .models import (
    DistributionAttemptStatus,
    NodeSelectionRequest,
    ShardDistributionAttempt,
    ShardDistributionExecution,
)
from .ports import (
    DistributionGenerationReaderPort,
    EncodedShardReaderPort,
    GenerationDistributionLifecyclePort,
    ShardPlacementReaderPort,
    ShardPlacementWriterPort,
    StorageChallengeIssuerPort,
    StorageNodeDirectoryPort,
    StorageReceiptVerifierPort,
)


class ShardDistributionError(RuntimeError):
    """Base error for invalid distribution requests or Generation metadata."""


class _OperationalDistributionFailure(RuntimeError):
    """A per-placement node/evidence failure that can be reported and retried."""


class ShardDistributionService:
    """Distribute every encoded shard and verify each resulting placement.

    The prototype creates at most one active placement per shard index in one
    invocation. Existing PENDING/STORED placements are resumed; VERIFIED
    placements are left untouched. FAILED placements are not reused. A
    DEGRADED Generation may be distributed again so missing shard indices can
    be retried; availability evaluation decides whether it becomes AVAILABLE.
    """

    _STORAGE_PREFIX = "generations"

    def __init__(
        self,
        *,
        generation_reader: DistributionGenerationReaderPort,
        shard_reader: EncodedShardReaderPort,
        node_directory: StorageNodeDirectoryPort,
        challenge_issuer: StorageChallengeIssuerPort,
        receipt_verifier: StorageReceiptVerifierPort,
        placement_reader: ShardPlacementReaderPort,
        placement_writer: ShardPlacementWriterPort,
        generation_lifecycle: GenerationDistributionLifecyclePort,
        clock_ms: Callable[[], int] | None = None,
    ) -> None:
        dependencies = (
            ("generation_reader", generation_reader, "get_generation"),
            ("shard_reader", shard_reader, "read_shard"),
            ("node_directory", node_directory, "select_node"),
            ("challenge_issuer", challenge_issuer, "issue"),
            ("receipt_verifier", receipt_verifier, "verify_storage_ack"),
            ("placement_reader", placement_reader, "list_for_shard"),
            ("placement_writer", placement_writer, "register_pending"),
            ("generation_lifecycle", generation_lifecycle, "start_storing"),
        )
        for name, dependency, method in dependencies:
            if dependency is None or not callable(getattr(dependency, method, None)):
                raise TypeError(f"{name} must provide {method}(...)")
        if clock_ms is not None and not callable(clock_ms):
            raise TypeError("clock_ms must be callable")

        self._generations = generation_reader
        self._shards = shard_reader
        self._nodes = node_directory
        self._challenges = challenge_issuer
        self._receipts = receipt_verifier
        self._placements = placement_reader
        self._placement_writer = placement_writer
        self._lifecycle = generation_lifecycle
        self._clock_ms = clock_ms or (lambda: time.time_ns() // 1_000_000)

    def distribute(self, generation_id: str) -> ShardDistributionExecution:
        """Distribute and challenge all shard indices for one Generation.

        Per-shard operational failures are returned as FAILED attempts so one
        unavailable node does not prevent attempts for the remaining shards.
        Invalid/missing Generation metadata is raised as ShardDistributionError.
        """
        if not isinstance(generation_id, str) or not generation_id.strip():
            raise ValueError("generation_id must be a non-empty string")

        generation = self._generations.get_generation(generation_id)
        if generation is None:
            raise ShardDistributionError(
                f"Generation {generation_id!r} does not exist"
            )
        if generation.status is GenerationStatus.ENCODED:
            generation = self._lifecycle.start_storing(
                generation_id, generation.updated_at
            )
            if generation.status is not GenerationStatus.STORING:
                raise ShardDistributionError(
                    "Generation lifecycle adapter did not enter STORING"
                )
        elif generation.status not in {
            GenerationStatus.STORING,
            GenerationStatus.DEGRADED,
        }:
            raise ShardDistributionError(
                f"Generation {generation_id!r} cannot be distributed from "
                f"{generation.status.value!r}"
            )

        shards = self._generations.list_shards(generation_id)
        if len(shards) != generation.total_shards:
            raise ShardDistributionError(
                "GenerationShard metadata count does not match Generation.total_shards"
            )
        by_index = {shard.shard_index: shard for shard in shards}
        expected_indices = set(range(generation.total_shards))
        if len(by_index) != len(shards) or set(by_index) != expected_indices:
            raise ShardDistributionError(
                "GenerationShard metadata must contain each shard index exactly once"
            )

        # Prototype policy: one distinct node per shard index, no replication.
        # Reserve every node already associated with this Generation, including
        # FAILED placements, so retries do not silently reuse a failed node.
        reserved_node_ids: set[str] = set()
        for shard_index in range(generation.total_shards):
            reserved_node_ids.update(
                placement.storage_node_id
                for placement in self._placements.list_for_shard(
                    generation_id, shard_index
                )
            )

        attempts: list[ShardDistributionAttempt] = []
        for shard_index in range(generation.total_shards):
            shard = by_index[shard_index]
            attempt = self._distribute_one(
                generation_id, shard, reserved_node_ids
            )
            attempts.append(attempt)
            if attempt.node_id is not None:
                reserved_node_ids.add(attempt.node_id)

        return ShardDistributionExecution(
            generation_id=generation_id,
            total_shards=generation.total_shards,
            attempts=tuple(attempts),
        )

    def _distribute_one(
        self, generation_id: str, shard, reserved_node_ids: set[str]
    ):
        persisted = self._placements.list_for_shard(generation_id, shard.shard_index)
        verified = next(
            (item for item in persisted if item.status is PlacementStatus.VERIFIED),
            None,
        )
        if verified is not None:
            return self._attempt_from_placement(verified)

        # Prefer a resumable Placement over allocating another node.
        placement = next(
            (
                item
                for item in persisted
                if item.status in (PlacementStatus.PENDING, PlacementStatus.STORED)
            ),
            None,
        )
        # Local artifact corruption is a Generation-level integrity failure,
        # not a Storage Node failure; detect it before creating a Placement.
        shard_data = None
        if placement is None or placement.status is PlacementStatus.PENDING:
            shard_data = self._read_verified_shard(generation_id, shard)

        if placement is None:
            excluded = frozenset(
                reserved_node_ids
                | {item.storage_node_id for item in persisted}
            )
            try:
                node = self._nodes.select_node(
                    NodeSelectionRequest(
                        generation_id=generation_id,
                        shard_index=shard.shard_index,
                        excluded_node_ids=excluded,
                    )
                )
            except Exception as exc:
                return self._failed_attempt(
                    generation_id, shard.shard_index, None, None, exc
                )
            node_id = node.identity.node_id
            if not isinstance(node_id, str) or not node_id.strip():
                raise ShardDistributionError("selected Storage Node has an invalid identity")
            if node_id in excluded:
                raise ShardDistributionError(
                    "node directory selected a node that was explicitly excluded"
                )
            now = self._clock_ms()
            placement = ShardPlacement(
                placement_id=str(uuid4()),
                generation_id=generation_id,
                shard_index=shard.shard_index,
                storage_node_id=node_id,
                storage_locator=self._storage_locator(generation_id, shard.shard_index),
                status=PlacementStatus.PENDING,
                created_at=now,
                updated_at=now,
            )
            placement = self._placement_writer.register_pending(placement)
            if (
                placement.generation_id != generation_id
                or placement.shard_index != shard.shard_index
                or placement.storage_node_id != node_id
                or placement.status is not PlacementStatus.PENDING
            ):
                raise ShardDistributionError(
                    "placement writer returned a record inconsistent with registration"
                )
        else:
            node = self._nodes.get_node(placement.storage_node_id)
            if node is None:
                if placement.status is PlacementStatus.PENDING:
                    self._placement_writer.mark_failed(placement)
                error = ShardDistributionError(
                    f"Storage node {placement.storage_node_id!r} is unavailable"
                )
                return self._failed_attempt(
                    generation_id, shard.shard_index, placement,
                    placement.storage_node_id, error,
                )
            if node.identity.node_id != placement.storage_node_id:
                raise ShardDistributionError(
                    "node directory returned a client with a mismatched identity"
                )

        if placement.status is PlacementStatus.PENDING:
            try:
                # shard_data was validated before the Placement was created or resumed.
                assert shard_data is not None
                actual_hash = hashlib.sha256(shard_data).digest()
                ack = node.store_shard(
                    StoreShardRequest(
                        placement_id=placement.placement_id,
                        generation_id=generation_id,
                        shard_index=shard.shard_index,
                        shard_hash=actual_hash.hex(),
                        shard_size=len(shard_data),
                        storage_locator=placement.storage_locator,
                        shard_data=shard_data,
                    )
                )
                ack_receipt = self._receipts.verify_storage_ack(placement, shard, ack)
            except Exception as exc:
                self._placement_writer.mark_failed(placement)
                return self._failed_attempt(
                    generation_id, shard.shard_index, placement, node.identity.node_id, exc
                )
            placement = self._placement_writer.mark_stored(placement, ack_receipt)

        if placement.status is PlacementStatus.STORED:
            envelope = self._challenges.issue(placement, shard)
            if not isinstance(envelope, StorageChallengeEnvelope):
                raise ShardDistributionError(
                    "challenge issuer returned an invalid challenge envelope"
                )
            try:
                response = node.prove_storage(envelope)
                verification_receipt = self._receipts.verify_storage_challenge_response(
                    placement,
                    shard,
                    envelope.challenge,
                    response,
                )
            except Exception as exc:
                # Keep STORED so a later invocation can issue a fresh challenge.
                return self._failed_attempt(
                    generation_id, shard.shard_index, placement, node.identity.node_id, exc
                )
            placement = self._placement_writer.mark_verified(
                placement, verification_receipt
            )

        return self._attempt_from_placement(placement)

    def _read_verified_shard(self, generation_id: str, shard) -> bytes:
        shard_data = self._shards.read_shard(generation_id, shard.shard_index)
        if not isinstance(shard_data, bytes) or len(shard_data) != shard.shard_size:
            raise ShardDistributionError("local encoded shard size mismatch")
        if hashlib.sha256(shard_data).digest() != shard.shard_hash:
            raise ShardDistributionError("local encoded shard hash mismatch")
        return shard_data

    @staticmethod
    def _failed_attempt(
        generation_id: str,
        shard_index: int,
        placement: ShardPlacement | None,
        node_id: str | None,
        error: Exception,
    ) -> ShardDistributionAttempt:
        return ShardDistributionAttempt(
            generation_id=generation_id,
            shard_index=shard_index,
            placement_id=placement.placement_id if placement is not None else None,
            node_id=node_id,
            status=DistributionAttemptStatus.FAILED,
            error_code=type(error).__name__,
            error_message=str(error) or type(error).__name__,
        )

    @staticmethod
    def _storage_locator(generation_id: str, shard_index: int) -> str:
        return f"{ShardDistributionService._STORAGE_PREFIX}/{generation_id}/shards/{shard_index}"

    @staticmethod
    def _attempt_from_placement(placement: ShardPlacement) -> ShardDistributionAttempt:
        status_map = {
            PlacementStatus.PENDING: DistributionAttemptStatus.PENDING,
            PlacementStatus.STORED: DistributionAttemptStatus.STORED,
            PlacementStatus.VERIFIED: DistributionAttemptStatus.VERIFIED,
            PlacementStatus.LOST: DistributionAttemptStatus.LOST,
            PlacementStatus.FAILED: DistributionAttemptStatus.FAILED,
        }
        status = status_map[placement.status]
        if status is DistributionAttemptStatus.FAILED:
            return ShardDistributionAttempt(
                generation_id=placement.generation_id,
                shard_index=placement.shard_index,
                placement_id=placement.placement_id,
                node_id=placement.storage_node_id,
                status=status,
                error_code="PlacementFailed",
                error_message="Placement is already marked FAILED",
            )
        return ShardDistributionAttempt(
            generation_id=placement.generation_id,
            shard_index=placement.shard_index,
            placement_id=placement.placement_id,
            node_id=placement.storage_node_id,
            status=status,
        )
