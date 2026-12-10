"""Check whether every ChunkRef is backed by submitted or stored data."""

from engram.metadata.logical.models import VersionDelta
from engram.metadata.physical.models import GenerationStatus
from engram.metadata.physical.repositories import GenerationRepository
from engram.metadata.physical.services import ChunkPlacementService


class ChunkAvailabilityIntegrityError(Exception):
    """Stored metadata changed or became inconsistent during availability check."""


class ChunkAvailabilityChecker:
    """Check availability of all chunks referenced by a VersionDelta.

    A chunk is considered available when:
    - it is included in the already-verified current submission; or
    - at least one valid ChunkPlacement points to a readable Generation.

    AVAILABLE and DEGRADED Generations are considered readable.
    """

    _READABLE_STATUSES = frozenset(
        {
            GenerationStatus.AVAILABLE,
            GenerationStatus.DEGRADED,
        }
    )

    def __init__(
        self,
        chunk_placement_service: ChunkPlacementService,
        generation_repository: GenerationRepository,
    ) -> None:
        if chunk_placement_service is None:
            raise TypeError("chunk_placement_service is required")
        if generation_repository is None:
            raise TypeError("generation_repository is required")

        self._placements = chunk_placement_service
        self._generations = generation_repository

    def check(
        self,
        delta: VersionDelta,
        submitted_chunk_ids: frozenset[str],
    ) -> bool:
        """Return whether every ChunkRef is backed by available data.

        submitted_chunk_ids must come from a submission whose encrypted
        chunk commitment has already been verified.

        Metadata integrity errors are intentionally allowed to propagate.
        """
        if not isinstance(delta, VersionDelta):
            raise TypeError("delta must be a VersionDelta")

        if not isinstance(submitted_chunk_ids, frozenset):
            raise TypeError("submitted_chunk_ids must be a frozenset")

        required_chunk_ids = {chunk_ref.chunk_id for chunk_ref in delta.added_chunks}

        # A submission must not introduce chunks outside this VersionDelta.
        if not submitted_chunk_ids.issubset(required_chunk_ids):
            return False

        for chunk_id in required_chunk_ids:
            if chunk_id in submitted_chunk_ids:
                continue

            if not self._is_stored_chunk_available(
                delta.object_id,
                chunk_id,
            ):
                return False

        return True

    def _is_stored_chunk_available(
        self,
        object_id: str,
        chunk_id: str,
    ) -> bool:
        placements = self._placements.list_for_chunk(
            object_id,
            chunk_id,
        )

        if not placements:
            return False

        has_readable_generation = False

        for placement in placements:
            self._placements.validate(placement.placement_id)

            generation = self._generations.get(placement.generation_id)

            if generation is None:
                raise ChunkAvailabilityIntegrityError(
                    "ChunkPlacement references a missing Generation"
                )

            if generation.status in self._READABLE_STATUSES:
                has_readable_generation = True

        return has_readable_generation
