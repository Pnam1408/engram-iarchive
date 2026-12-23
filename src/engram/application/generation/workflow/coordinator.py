"""Resumable orchestration for the sealed-Generation processing pipeline."""

from __future__ import annotations

import threading

from engram.application.generation.distribution.models import (
    ShardDistributionExecution,
)
from engram.metadata.physical.models import Generation, GenerationStatus

from .models import (
    GenerationAvailabilityResult,
    GenerationWorkflowResult,
    GenerationWorkflowStage,
    ShardDistributionResult,
)
from .ports import (
    GenerationAvailabilityPort,
    GenerationProcessingPort,
    GenerationStateReaderPort,
    ShardDistributionPort,
    ChunkMetadataPublicationPort,
)


class GenerationWorkflowError(RuntimeError):
    """Base error for Generation workflow failures."""


class GenerationWorkflowNotFoundError(GenerationWorkflowError):
    """The requested Generation does not exist."""


class GenerationWorkflowStateError(GenerationWorkflowError):
    """The Generation is in a state the workflow cannot process."""


class GenerationWorkflowIntegrityError(GenerationWorkflowError):
    """A component returned an artifact or result inconsistent with the workflow."""


class GenerationWorkflowCoordinator:
    """Coordinate processing, distribution, and availability for one Generation.

    The coordinator does not persist a separate workflow state. It reconstructs
    progress from Generation lifecycle metadata and durable artifacts on every
    invocation. Its lock only serializes calls made through this instance; the
    metadata services' optimistic concurrency checks remain authoritative.
    """

    _POST_MANIFEST_STATES = {
        GenerationStatus.SEALED,
        GenerationStatus.ENCODING,
        GenerationStatus.ENCODED,
        GenerationStatus.STORING,
        GenerationStatus.AVAILABLE,
        GenerationStatus.DEGRADED,
        GenerationStatus.LOST,
    }
    _POST_ENCODING_STATES = {
        GenerationStatus.STORING,
        GenerationStatus.AVAILABLE,
        GenerationStatus.DEGRADED,
        GenerationStatus.LOST,
    }

    def __init__(
        self,
        *,
        processing: GenerationProcessingPort,
        state_reader: GenerationStateReaderPort,
        distribution: ShardDistributionPort,
        availability: GenerationAvailabilityPort,
        chunk_metadata_publisher: ChunkMetadataPublicationPort,
    ) -> None:
        dependencies = (
            (
                "processing",
                processing,
                ("finalize_manifest", "encode_generation", "commit_shards"),
            ),
            ("state_reader", state_reader, ("get_generation",)),
            ("distribution", distribution, ("distribute",)),
            ("availability", availability, ("evaluate",)),
            (
                "chunk_metadata_publisher",
                chunk_metadata_publisher,
                ("publish",),
            ),
        )
        for name, dependency, methods in dependencies:
            if dependency is None:
                raise TypeError(f"{name} is required")
            for method in methods:
                if not callable(getattr(dependency, method, None)):
                    raise TypeError(f"{name} must provide {method}(...) ")

        self._processing = processing
        self._states = state_reader
        self._distribution = distribution
        self._availability = availability
        self._chunk_metadata_publisher = chunk_metadata_publisher
        self._lock = threading.RLock()

    def run(self, generation_id: str) -> GenerationWorkflowResult:
        """Run or resume the pipeline until it reaches an availability decision.

        If fewer than ``data_shards`` unique shard indices are VERIFIED after a
        distribution attempt, availability evaluation is deferred. This keeps
        a retryable Generation in STORING/DEGRADED instead of prematurely making
        LOST terminal. Once at least ``data_shards`` are verified, availability
        is evaluated and persisted (DEGRADED or AVAILABLE).
        """
        if not isinstance(generation_id, str) or not generation_id.strip():
            raise ValueError("generation_id must be a non-empty string")

        with self._lock:
            generation = self._require_generation(generation_id)
            completed: list[GenerationWorkflowStage] = []
            distribution_result: ShardDistributionResult | None = None
            availability_result: GenerationAvailabilityResult | None = None

            # Manifest finalization is the only operation that consumes the
            # OPEN Buffer. It is idempotent for SEALED, and recovery-safe when
            # a previous call persisted the Manifest before sealing metadata.
            if generation.status in {GenerationStatus.OPEN, GenerationStatus.SEALED}:
                finalized = self._processing.finalize_manifest(generation_id)
                finalized_generation = getattr(finalized, "generation", None)
                self._require_component_generation(
                    finalized_generation,
                    generation_id,
                    expected_status=GenerationStatus.SEALED,
                    component="finalize_manifest",
                )
                generation = self._require_generation(generation_id)
                if generation.status is not GenerationStatus.SEALED:
                    raise GenerationWorkflowIntegrityError(
                        "Manifest finalization did not leave the Generation SEALED"
                    )
            elif generation.status in self._POST_MANIFEST_STATES:
                pass
            else:
                raise GenerationWorkflowStateError(
                    f"Generation {generation_id!r} cannot enter workflow from "
                    f"{generation.status.value!r}"
                )
            completed.append(GenerationWorkflowStage.MANIFEST_FINALIZATION)

            # SEALED/ENCODING/ENCODED may represent an interrupted encoding or
            # commitment stage. Both Manager calls are intentionally repeated:
            # encode_generation recovers local shards, commit_shards is idempotent.
            if generation.status in {
                GenerationStatus.SEALED,
                GenerationStatus.ENCODING,
                GenerationStatus.ENCODED,
            }:
                encoding = self._processing.encode_generation(generation_id)
                encoding_generation = getattr(encoding, "generation", None)
                self._require_component_generation(
                    encoding_generation,
                    generation_id,
                    expected_status=GenerationStatus.ENCODED,
                    component="encode_generation",
                )
                completed.append(GenerationWorkflowStage.ERASURE_ENCODING)

                commitment = self._processing.commit_shards(
                    generation_id,
                    encoding=encoding,
                )
                commitment_generation = getattr(commitment, "generation", None)
                self._require_component_generation(
                    commitment_generation,
                    generation_id,
                    expected_status=GenerationStatus.ENCODED,
                    component="commit_shards",
                )
                completed.append(GenerationWorkflowStage.SHARD_COMMITMENT)
                generation = self._require_generation(generation_id)
                if generation.status is not GenerationStatus.ENCODED:
                    raise GenerationWorkflowIntegrityError(
                        "Shard commitment completed but Generation is not ENCODED"
                    )
            elif generation.status in self._POST_ENCODING_STATES:
                # Reaching STORING or a later state proves that encoding and
                # shard commitments preceded distribution in this workflow.
                completed.extend(
                    (
                        GenerationWorkflowStage.ERASURE_ENCODING,
                        GenerationWorkflowStage.SHARD_COMMITMENT,
                    )
                )
            else:
                raise GenerationWorkflowStateError(
                    f"Generation {generation_id!r} cannot continue encoding from "
                    f"{generation.status.value!r}"
                )

            # AVAILABLE and LOST are terminal for distribution. DEGRADED remains
            # retryable: distribution service resumes STORED placements and can
            # allocate a different node for a FAILED placement.
            if generation.status in {
                GenerationStatus.ENCODED,
                GenerationStatus.STORING,
                GenerationStatus.DEGRADED,
            }:
                execution = self._distribution.distribute(generation_id)
                distribution_result = self._summarize_distribution(
                    generation_id, execution
                )
                completed.append(GenerationWorkflowStage.SHARD_DISTRIBUTION)
                generation = self._require_generation(generation_id)

                # LOST is terminal in the current lifecycle policy. Do not mark
                # a Generation LOST solely because this invocation has not yet
                # achieved k verified indices; a later run may retry distribution.
                if distribution_result.verified_placements >= generation.data_shards:
                    availability_result = self._availability.evaluate(generation_id)
                    self._validate_availability_result(
                        generation_id, availability_result
                    )
                    completed.append(GenerationWorkflowStage.AVAILABILITY_EVALUATION)
                    generation = self._require_generation(generation_id)
            elif generation.status in {
                GenerationStatus.AVAILABLE,
                GenerationStatus.LOST,
            }:
                completed.extend((GenerationWorkflowStage.SHARD_DISTRIBUTION,))
                # Re-evaluate an already terminal Generation only to confirm the
                # persisted snapshot still agrees. LOST cannot be resurrected.
                availability_result = self._availability.evaluate(generation_id)
                self._validate_availability_result(generation_id, availability_result)
                completed.append(GenerationWorkflowStage.AVAILABILITY_EVALUATION)
                generation = self._require_generation(generation_id)
            else:
                raise GenerationWorkflowStateError(
                    f"Generation {generation_id!r} cannot enter distribution from "
                    f"{generation.status.value!r}"
                )

            # Publish logical Chunk metadata only after the persisted
            # Generation has been confirmed AVAILABLE.
            generation = self._require_generation(generation_id)

            if generation.status is GenerationStatus.AVAILABLE:
                if generation.completed_at is None:
                    raise GenerationWorkflowIntegrityError(
                        "AVAILABLE Generation is missing completed_at"
                    )

                self._chunk_metadata_publisher.publish(generation)

                completed.append(GenerationWorkflowStage.CHUNK_METADATA_PUBLICATION)

            return GenerationWorkflowResult(
                generation_id=generation_id,
                generation_status=generation.status,
                completed_stages=tuple(completed),
                distribution=distribution_result,
                availability=availability_result,
            )

    def _require_generation(self, generation_id: str) -> Generation:
        generation = self._states.get_generation(generation_id)
        if generation is None:
            raise GenerationWorkflowNotFoundError(
                f"Generation {generation_id!r} does not exist"
            )
        if generation.generation_id != generation_id:
            raise GenerationWorkflowIntegrityError(
                "State reader returned a different Generation"
            )
        return generation

    @staticmethod
    def _require_component_generation(
        generation: object,
        generation_id: str,
        *,
        expected_status: GenerationStatus,
        component: str,
    ) -> None:
        if not isinstance(generation, Generation):
            raise GenerationWorkflowIntegrityError(
                f"{component} did not return a Generation"
            )
        if generation.generation_id != generation_id:
            raise GenerationWorkflowIntegrityError(
                f"{component} returned a Generation with a different ID"
            )
        if generation.status is not expected_status:
            raise GenerationWorkflowIntegrityError(
                f"{component} returned status {generation.status.value!r}; "
                f"expected {expected_status.value!r}"
            )

    @staticmethod
    def _summarize_distribution(
        generation_id: str,
        execution: ShardDistributionExecution,
    ) -> ShardDistributionResult:
        if not isinstance(execution, ShardDistributionExecution):
            raise GenerationWorkflowIntegrityError(
                "Distribution service returned an invalid execution result"
            )
        if execution.generation_id != generation_id:
            raise GenerationWorkflowIntegrityError(
                "Distribution result belongs to another Generation"
            )
        return ShardDistributionResult(
            generation_id=generation_id,
            total_shards=execution.total_shards,
            created_placements=execution.created_placements,
            stored_placements=execution.stored_placements,
            verified_placements=execution.verified_placements,
            pending_placements=execution.pending_placements,
            failed_placements=execution.failed_placements,
        )

    @staticmethod
    def _validate_availability_result(
        generation_id: str,
        result: GenerationAvailabilityResult,
    ) -> None:
        if not isinstance(result, GenerationAvailabilityResult):
            raise GenerationWorkflowIntegrityError(
                "Availability service returned an invalid result"
            )
        if result.generation_id != generation_id:
            raise GenerationWorkflowIntegrityError(
                "Availability result belongs to another Generation"
            )
