from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest

from engram.application.generation.distribution.models import (
    DistributionAttemptStatus,
    ShardDistributionAttempt,
    ShardDistributionExecution,
)
from engram.application.generation.workflow import (
    GenerationWorkflowCoordinator,
    GenerationWorkflowIntegrityError,
    GenerationWorkflowNotFoundError,
    GenerationWorkflowStage,
    GenerationWorkflowStateError,
)
from engram.application.generation.workflow.models import (
    GenerationAvailabilityResult,
)
from engram.metadata.physical.models import Generation, GenerationStatus
from engram.metadata.physical.services import ShardAvailabilitySnapshot


class FakeStateReader:
    def __init__(self, generation: Generation | None):
        self.generation = generation

    def get_generation(self, generation_id: str):
        if self.generation is None or self.generation.generation_id != generation_id:
            return None
        return self.generation


class FakeProcessing:
    def __init__(self, state: FakeStateReader):
        self.state = state
        self.calls: list[str] = []

    def finalize_manifest(self, generation_id: str):
        self.calls.append("manifest")
        self.state.generation = replace(
            self.state.generation,
            status=GenerationStatus.SEALED,
            sealed_at=2,
            updated_at=2,
        )
        return SimpleNamespace(generation=self.state.generation)

    def encode_generation(self, generation_id: str):
        self.calls.append("encode")
        current = self.state.generation
        self.state.generation = replace(
            current,
            status=GenerationStatus.ENCODED,
            encoded_at=3,
            updated_at=3,
        )
        return SimpleNamespace(generation=self.state.generation)

    def commit_shards(self, generation_id: str, *, encoding):
        self.calls.append("commit")
        return SimpleNamespace(generation=self.state.generation)


class FakeDistribution:
    def __init__(self, state: FakeStateReader, verified_count: int):
        self.state = state
        self.verified_count = verified_count
        self.calls = 0

    def distribute(self, generation_id: str):
        self.calls += 1
        current = self.state.generation

        if current.status is GenerationStatus.ENCODED:
            self.state.generation = replace(
                current,
                status=GenerationStatus.STORING,
            )
            current = self.state.generation

        attempts = []
        for index in range(current.total_shards):
            if index < self.verified_count:
                status = DistributionAttemptStatus.VERIFIED
            else:
                status = DistributionAttemptStatus.PENDING

            attempts.append(
                ShardDistributionAttempt(
                    generation_id=generation_id,
                    shard_index=index,
                    placement_id=f"placement-{index}",
                    node_id=f"node-{index}",
                    status=status,
                )
            )

        return ShardDistributionExecution(
            generation_id=generation_id,
            total_shards=current.total_shards,
            attempts=tuple(attempts),
        )


class FakeAvailability:
    def __init__(
        self,
        state: FakeStateReader,
        verified_indices: frozenset[int],
    ):
        self.state = state
        self.verified_indices = verified_indices
        self.calls = 0

    def evaluate(self, generation_id: str):
        self.calls += 1
        current = self.state.generation
        count = len(self.verified_indices)

        if count == current.total_shards:
            target = GenerationStatus.AVAILABLE
        elif count >= current.data_shards:
            target = GenerationStatus.DEGRADED
        else:
            target = GenerationStatus.LOST

        if current.status is not target:
            self.state.generation = replace(
                current,
                status=target,
                completed_at=4,
                updated_at=4,
            )

        return GenerationAvailabilityResult(
            generation_id=generation_id,
            data_shards=current.data_shards,
            total_shards=current.total_shards,
            snapshot=ShardAvailabilitySnapshot(
                generation_id,
                self.verified_indices,
            ),
            status=target,
        )


class FakeChunkMetadataPublisher:
    def __init__(self):
        self.calls: list[Generation] = []
        self.error: Exception | None = None

    def publish(self, generation: Generation) -> None:
        self.calls.append(generation)

        if self.error is not None:
            raise self.error


def make_generation(status: GenerationStatus) -> Generation:
    kwargs = {
        "generation_id": str(uuid4()),
        "data_shards": 2,
        "total_shards": 3,
        "status": status,
        "created_at": 1,
        "updated_at": 1,
    }

    if status is not GenerationStatus.OPEN:
        kwargs.update(
            sealed_at=2,
            updated_at=2,
        )

    if status in {
        GenerationStatus.ENCODED,
        GenerationStatus.STORING,
        GenerationStatus.AVAILABLE,
        GenerationStatus.DEGRADED,
        GenerationStatus.LOST,
    }:
        kwargs.update(
            encoded_at=3,
            updated_at=3,
        )

    if status in {
        GenerationStatus.AVAILABLE,
        GenerationStatus.DEGRADED,
        GenerationStatus.FAILED,
        GenerationStatus.LOST,
    }:
        kwargs.update(
            completed_at=4,
            updated_at=4,
        )

    return Generation(**kwargs)


def build_workflow(
    status: GenerationStatus,
    *,
    verified_count: int = 3,
    availability_indices: frozenset[int] | None = None,
):
    state = FakeStateReader(make_generation(status))
    processing = FakeProcessing(state)
    distribution = FakeDistribution(state, verified_count)

    indices = (
        availability_indices
        if availability_indices is not None
        else frozenset(range(verified_count))
    )

    availability = FakeAvailability(state, indices)
    chunk_publisher = FakeChunkMetadataPublisher()

    workflow = GenerationWorkflowCoordinator(
        processing=processing,
        state_reader=state,
        distribution=distribution,
        availability=availability,
        chunk_metadata_publisher=chunk_publisher,
    )

    return (
        workflow,
        state,
        processing,
        distribution,
        availability,
        chunk_publisher,
    )


def test_open_generation_runs_complete_pipeline_to_available():
    (
        workflow,
        state,
        processing,
        distribution,
        availability,
        publisher,
    ) = build_workflow(
        GenerationStatus.OPEN,
        verified_count=3,
    )

    result = workflow.run(state.generation.generation_id)

    assert result.generation_status is GenerationStatus.AVAILABLE
    assert result.completed_stages == tuple(GenerationWorkflowStage)
    assert result.availability.status is GenerationStatus.AVAILABLE

    assert processing.calls == ["manifest", "encode", "commit"]
    assert distribution.calls == 1
    assert availability.calls == 1

    assert len(publisher.calls) == 1
    assert publisher.calls[0].status is GenerationStatus.AVAILABLE
    assert publisher.calls[0].completed_at == 4


def test_encoding_state_resumes_without_repeating_manifest_finalization():
    (
        workflow,
        state,
        processing,
        distribution,
        availability,
        publisher,
    ) = build_workflow(
        GenerationStatus.ENCODING,
        verified_count=3,
    )

    result = workflow.run(state.generation.generation_id)

    assert result.generation_status is GenerationStatus.AVAILABLE
    assert processing.calls == ["encode", "commit"]

    assert result.completed_stages[0] is GenerationWorkflowStage.MANIFEST_FINALIZATION

    assert len(publisher.calls) == 1


def test_storing_generation_resumes_distribution_without_reencoding():
    (
        workflow,
        state,
        processing,
        distribution,
        availability,
        publisher,
    ) = build_workflow(
        GenerationStatus.STORING,
        verified_count=3,
    )

    result = workflow.run(state.generation.generation_id)

    assert result.generation_status is GenerationStatus.AVAILABLE
    assert processing.calls == []
    assert distribution.calls == 1
    assert result.completed_stages == tuple(GenerationWorkflowStage)

    assert len(publisher.calls) == 1


def test_degraded_generation_can_retry_distribution_and_become_available():
    (
        workflow,
        state,
        processing,
        distribution,
        availability,
        publisher,
    ) = build_workflow(
        GenerationStatus.DEGRADED,
        verified_count=3,
    )

    result = workflow.run(state.generation.generation_id)

    assert result.generation_status is GenerationStatus.AVAILABLE
    assert processing.calls == []
    assert distribution.calls == 1
    assert availability.calls == 1

    assert len(publisher.calls) == 1


def test_degraded_generation_is_not_published_when_still_degraded():
    (
        workflow,
        state,
        processing,
        distribution,
        availability,
        publisher,
    ) = build_workflow(
        GenerationStatus.DEGRADED,
        verified_count=2,
    )

    result = workflow.run(state.generation.generation_id)

    assert result.generation_status is GenerationStatus.DEGRADED
    assert availability.calls == 1

    assert GenerationWorkflowStage.CHUNK_METADATA_PUBLICATION not in (
        result.completed_stages
    )
    assert publisher.calls == []


def test_below_data_shards_defers_availability_to_keep_distribution_retryable():
    (
        workflow,
        state,
        processing,
        distribution,
        availability,
        publisher,
    ) = build_workflow(
        GenerationStatus.ENCODED,
        verified_count=1,
    )

    result = workflow.run(state.generation.generation_id)

    assert result.generation_status is GenerationStatus.STORING
    assert result.availability is None

    assert GenerationWorkflowStage.SHARD_DISTRIBUTION in result.completed_stages
    assert (
        GenerationWorkflowStage.AVAILABILITY_EVALUATION not in result.completed_stages
    )

    assert availability.calls == 0
    assert publisher.calls == []


def test_available_generation_reconciles_and_publishes_metadata():
    (
        workflow,
        state,
        processing,
        distribution,
        availability,
        publisher,
    ) = build_workflow(
        GenerationStatus.AVAILABLE,
        verified_count=3,
        availability_indices=frozenset({0, 1, 2}),
    )

    result = workflow.run(state.generation.generation_id)

    assert result.generation_status is GenerationStatus.AVAILABLE
    assert processing.calls == []
    assert distribution.calls == 0
    assert availability.calls == 1

    assert len(publisher.calls) == 1
    assert GenerationWorkflowStage.CHUNK_METADATA_PUBLICATION in result.completed_stages


def test_lost_generation_is_not_distributed_or_published_again():
    (
        workflow,
        state,
        processing,
        distribution,
        availability,
        publisher,
    ) = build_workflow(
        GenerationStatus.LOST,
        verified_count=1,
        availability_indices=frozenset({0}),
    )

    result = workflow.run(state.generation.generation_id)

    assert result.generation_status is GenerationStatus.LOST
    assert distribution.calls == 0
    assert availability.calls == 1

    assert publisher.calls == []
    assert (
        GenerationWorkflowStage.CHUNK_METADATA_PUBLICATION
        not in result.completed_stages
    )


def test_publisher_failure_fails_workflow_without_completing_publication():
    (
        workflow,
        state,
        processing,
        distribution,
        availability,
        publisher,
    ) = build_workflow(
        GenerationStatus.OPEN,
        verified_count=3,
    )

    publisher.error = RuntimeError("publication failed")

    with pytest.raises(RuntimeError, match="publication failed"):
        workflow.run(state.generation.generation_id)

    assert state.generation.status is GenerationStatus.AVAILABLE
    assert len(publisher.calls) == 1


def test_retry_after_publisher_failure_retries_publication():
    (
        workflow,
        state,
        processing,
        distribution,
        availability,
        publisher,
    ) = build_workflow(
        GenerationStatus.OPEN,
        verified_count=3,
    )

    publisher.error = RuntimeError("temporary publication failure")

    with pytest.raises(RuntimeError, match="temporary publication failure"):
        workflow.run(state.generation.generation_id)

    assert state.generation.status is GenerationStatus.AVAILABLE
    assert len(publisher.calls) == 1

    publisher.error = None

    result = workflow.run(state.generation.generation_id)

    assert result.generation_status is GenerationStatus.AVAILABLE
    assert distribution.calls == 1
    assert availability.calls == 2
    assert len(publisher.calls) == 2

    assert GenerationWorkflowStage.CHUNK_METADATA_PUBLICATION in result.completed_stages


def test_missing_generation_is_rejected():
    workflow, state, *_ = build_workflow(GenerationStatus.OPEN)

    with pytest.raises(GenerationWorkflowNotFoundError):
        workflow.run(str(uuid4()))


def test_failed_generation_state_is_rejected():
    workflow, state, *_ = build_workflow(GenerationStatus.FAILED)

    with pytest.raises(GenerationWorkflowStateError):
        workflow.run(state.generation.generation_id)


def test_distribution_result_for_another_generation_is_rejected():
    (
        _,
        state,
        processing,
        _,
        availability,
        publisher,
    ) = build_workflow(GenerationStatus.STORING)

    class WrongGenerationDistribution:
        def distribute(self, generation_id):
            return ShardDistributionExecution(
                generation_id=str(uuid4()),
                total_shards=3,
                attempts=(),
            )

    workflow = GenerationWorkflowCoordinator(
        processing=processing,
        state_reader=state,
        distribution=WrongGenerationDistribution(),
        availability=availability,
        chunk_metadata_publisher=publisher,
    )

    with pytest.raises(
        GenerationWorkflowIntegrityError,
        match="another Generation",
    ):
        workflow.run(state.generation.generation_id)

    assert publisher.calls == []
