"""Infrastructure adapters used by ShardDistributionService.

These adapters deliberately implement only the distribution ports. They do
not mutate Generation/Placement metadata and do not perform proof verification.
"""

from __future__ import annotations

import hashlib
import secrets
import threading
import time
from dataclasses import dataclass
from collections.abc import Callable, Iterable
from uuid import uuid4

from engram.application.challenge.context_builder import ChallengeContextBuilder
from engram.challenge.models import (
    NodeCommitmentContext,
    StorageChallenge,
    StorageChallengeEnvelope,
)
from engram.metadata.physical.models import (
    GenerationShard,
    PlacementStatus,
    ShardPlacement,
)
from engram.metadata.physical.repositories.generation_shards import (
    GenerationShardRepository,
)
from engram.processing.exceptions import StorageError
from engram.processing.storage.base import StorageBackend
from engram.processing.storage.nodes.base import StorageNodeClient
from engram.processing.storage.nodes.models import NodeIdentity
from engram.zk.shard_post.models import ShardPoStCircuitConfig

from .models import NodeSelectionRequest


class DistributionAdapterError(RuntimeError):
    """Base error raised by a distribution infrastructure adapter."""


class EncodedShardNotFoundError(DistributionAdapterError):
    """The expected local encoded shard or its metadata does not exist."""


class EncodedShardIntegrityError(DistributionAdapterError):
    """Local encoded shard bytes disagree with immutable Generation metadata."""


class NoEligibleStorageNodeError(DistributionAdapterError):
    """No registered node satisfies the current selection constraints."""


class StorageNodeRegistrationError(DistributionAdapterError):
    """A node registration conflicts with an existing node identity."""


class StorageChallengeIssuanceError(DistributionAdapterError):
    """A challenge cannot be constructed from the supplied dependencies."""


@dataclass(frozen=True, slots=True)
class ChallengeChainContext:
    """Epoch and block identifier captured from one consistent chain snapshot."""

    epoch: int
    block_id: str

    def __post_init__(self) -> None:
        if type(self.epoch) is not int or self.epoch < 0:
            raise ValueError("epoch must be a non-negative integer")
        if not isinstance(self.block_id, str) or not self.block_id.strip():
            raise ValueError("block_id must be a non-empty string")


class StorageBackendEncodedShardReader:
    """Read local encoded shard bytes and validate them against GenerationShard.

    ``StorageProcessor`` writes to this same backend using the canonical key
    ``generations/{generation_id}/shards/{shard_index}``. Metadata lookup is
    intentionally delegated to GenerationShardRepository.
    """

    _PREFIX = "generations"

    def __init__(
        self,
        *,
        backend: StorageBackend,
        shard_repository: GenerationShardRepository,
    ) -> None:
        if backend is None:
            raise TypeError("backend is required")
        if shard_repository is None or not callable(getattr(shard_repository, "get", None)):
            raise TypeError("shard_repository must provide get(generation_id, shard_index)")
        self._backend = backend
        self._shards = shard_repository

    @classmethod
    def storage_key(cls, generation_id: str, shard_index: int) -> str:
        if not isinstance(generation_id, str) or not generation_id.strip():
            raise ValueError("generation_id must be a non-empty string")
        if any(part in generation_id for part in ("/", "\\", "\x00")) or generation_id in {".", ".."}:
            raise ValueError("generation_id must be a single path component")
        if type(shard_index) is not int or shard_index < 0:
            raise ValueError("shard_index must be a non-negative integer")
        return f"{cls._PREFIX}/{generation_id}/shards/{shard_index}"

    def read_shard(self, generation_id: str, shard_index: int) -> bytes:
        key = self.storage_key(generation_id, shard_index)
        shard = self._shards.get(generation_id, shard_index)
        if shard is None:
            raise EncodedShardNotFoundError(
                f"GenerationShard metadata not found: {generation_id}/{shard_index}"
            )
        if not isinstance(shard, GenerationShard):
            raise EncodedShardIntegrityError("repository returned invalid GenerationShard metadata")
        if shard.generation_id != generation_id or shard.shard_index != shard_index:
            raise EncodedShardIntegrityError("GenerationShard metadata key mismatch")

        try:
            stored = self._backend.stat(key)
            data = self._backend.get(key)
        except StorageError as exc:
            raise EncodedShardNotFoundError(
                f"Cannot read local encoded shard {generation_id}/{shard_index}"
            ) from exc

        if not isinstance(data, bytes) or len(data) != shard.shard_size:
            raise EncodedShardIntegrityError("local encoded shard size mismatch")
        digest = hashlib.sha256(data).digest()
        if digest != shard.shard_hash:
            raise EncodedShardIntegrityError("local encoded shard hash mismatch")
        if (
            stored.key != key
            or stored.size != shard.shard_size
            or stored.sha256 != digest.hex()
        ):
            raise EncodedShardIntegrityError(
                "local storage backend metadata disagrees with GenerationShard"
            )
        return data


class InMemoryStorageNodeDirectory:
    """Thread-safe in-process directory for the current storage-node prototype.

    Selection is deterministic (ascending node ID) to make simulations and
    tests reproducible. A later network-backed directory can implement the
    same port without changing ShardDistributionService.
    """

    def __init__(self, nodes: Iterable[StorageNodeClient] = ()) -> None:
        self._lock = threading.RLock()
        self._nodes: dict[str, StorageNodeClient] = {}
        for node in nodes:
            self.register(node)

    @staticmethod
    def _validate_node(node: StorageNodeClient) -> str:
        if node is None:
            raise TypeError("node is required")
        identity = getattr(node, "identity", None)
        if not isinstance(identity, NodeIdentity):
            raise TypeError("node.identity must be a NodeIdentity")
        for method in ("store_shard", "read_shard", "prove_storage", "has_shard"):
            if not callable(getattr(node, method, None)):
                raise TypeError(f"node must provide {method}(...)" )
        return identity.node_id

    def register(self, node: StorageNodeClient) -> None:
        node_id = self._validate_node(node)
        with self._lock:
            current = self._nodes.get(node_id)
            if current is node:
                return
            if current is not None:
                raise StorageNodeRegistrationError(
                    f"Storage Node {node_id!r} is already registered"
                )
            self._nodes[node_id] = node

    def unregister(self, node_id: str) -> StorageNodeClient | None:
        if not isinstance(node_id, str) or not node_id.strip():
            raise ValueError("node_id must be a non-empty string")
        with self._lock:
            return self._nodes.pop(node_id, None)

    def get_node(self, node_id: str) -> StorageNodeClient | None:
        if not isinstance(node_id, str) or not node_id.strip():
            raise ValueError("node_id must be a non-empty string")
        with self._lock:
            return self._nodes.get(node_id)

    def select_node(self, request: NodeSelectionRequest) -> StorageNodeClient:
        if not isinstance(request, NodeSelectionRequest):
            raise TypeError("request must be a NodeSelectionRequest")
        with self._lock:
            for node_id in sorted(self._nodes):
                if node_id not in request.excluded_node_ids:
                    return self._nodes[node_id]
        raise NoEligibleStorageNodeError(
            f"No eligible Storage Node for Generation {request.generation_id!r}, "
            f"shard {request.shard_index}"
        )

    @property
    def node_ids(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._nodes))


class ChallengeContextStorageChallengeIssuer:
    """Create fresh node challenges from persisted shard commitment metadata.

    Epoch and block ID are injected because they belong to the chain/consensus
    context. ``chunk_index`` is sampled uniformly with ``secrets.randbelow``
    from the configured PoSt circuit's valid chunk range.
    """

    def __init__(
        self,
        *,
        context_builder: ChallengeContextBuilder,
        circuit_config: ShardPoStCircuitConfig,
        chain_context_provider: Callable[[ShardPlacement, GenerationShard], ChallengeChainContext],
        clock_ms: Callable[[], int] | None = None,
        randbelow: Callable[[int], int] | None = None,
    ) -> None:
        if context_builder is None or not callable(getattr(context_builder, "build", None)):
            raise TypeError("context_builder must provide build(generation_id, shard_index)")
        if not isinstance(circuit_config, ShardPoStCircuitConfig):
            raise TypeError("circuit_config must be a ShardPoStCircuitConfig")
        if not callable(chain_context_provider):
            raise TypeError("chain_context_provider must be callable")
        if clock_ms is not None and not callable(clock_ms):
            raise TypeError("clock_ms must be callable")
        if randbelow is not None and not callable(randbelow):
            raise TypeError("randbelow must be callable")
        self._context_builder = context_builder
        self._circuit = circuit_config
        self._chain_context_provider = chain_context_provider
        self._clock_ms = clock_ms or (lambda: time.time_ns() // 1_000_000)
        self._randbelow = randbelow or secrets.randbelow

    def issue(
        self,
        placement: ShardPlacement,
        shard: GenerationShard,
    ) -> StorageChallengeEnvelope:
        if not isinstance(placement, ShardPlacement):
            raise TypeError("placement must be a ShardPlacement")
        if not isinstance(shard, GenerationShard):
            raise TypeError("shard must be a GenerationShard")
        if placement.status is not PlacementStatus.STORED:
            raise StorageChallengeIssuanceError("challenge requires a STORED placement")
        if (
            placement.generation_id != shard.generation_id
            or placement.shard_index != shard.shard_index
        ):
            raise StorageChallengeIssuanceError(
                "GenerationShard does not match the supplied Placement"
            )

        try:
            context = self._context_builder.build(
                placement.generation_id,
                placement.shard_index,
            )
            chain_context = self._chain_context_provider(placement, shard)
            issued_at = self._clock_ms()
            chunk_index = self._randbelow(self._circuit.n_chunks)
        except Exception as exc:
            raise StorageChallengeIssuanceError("cannot construct Storage Challenge") from exc

        if not isinstance(context, NodeCommitmentContext):
            raise StorageChallengeIssuanceError("context builder returned invalid commitment context")
        if context.generation_id != placement.generation_id or context.shard_index != placement.shard_index:
            raise StorageChallengeIssuanceError("commitment context does not match Placement")
        if not isinstance(chain_context, ChallengeChainContext):
            raise StorageChallengeIssuanceError(
                "chain context provider returned an invalid snapshot"
            )
        if type(issued_at) is not int or issued_at < 0:
            raise StorageChallengeIssuanceError("clock_ms must return a non-negative integer")
        if type(chunk_index) is not int or not 0 <= chunk_index < self._circuit.n_chunks:
            raise StorageChallengeIssuanceError("chunk selector returned an out-of-range index")

        challenge = StorageChallenge(
            challenge_id=str(uuid4()),
            node_id=placement.storage_node_id,
            generation_id=placement.generation_id,
            global_root=str(context.global_root),
            epoch=chain_context.epoch,
            block_id=chain_context.block_id,
            shard_index=placement.shard_index,
            chunk_index=chunk_index,
            issued_at=issued_at,
        )
        return StorageChallengeEnvelope(
            challenge=challenge,
            commitment_context=context,
        )
