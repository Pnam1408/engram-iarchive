"""Local mock storage node used by the distribution prototype."""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable

from engram.processing.exceptions import (
    StorageConflictError,
    StorageError,
    StorageIntegrityError,
    StorageNotFoundError,
)
from engram.processing.storage.base import StorageBackend
from engram.processing.storage.models import StorageObject
from engram.processing.storage.nodes.base import NodeSigner
from engram.processing.storage.nodes.exceptions import (
    StorageNodeIntegrityError,
    StorageNodeShardNotFoundError,
    StorageNodeUnavailableError,
)
from engram.processing.storage.nodes.models import (
    NodeIdentity,
    ReadShardRequest,
    ReadShardResult,
    StoreShardRequest,
    StoreShardResult,
)
from engram.processing.storage.nodes.signing.payloads import (
    StorageAckSigningFields,
    canonical_storage_ack_payload,
)


class MockStorageNode:
    """A storage node backed by an independent immutable storage backend.

    The node owns only its identity, signer and local storage backend. It does
    not access network metadata or update placement/receipt/lifecycle state.
    """

    def __init__(
        self,
        identity: NodeIdentity,
        backend: StorageBackend,
        signer: NodeSigner,
        *,
        clock_ms: Callable[[], int] | None = None,
    ) -> None:
        if not isinstance(identity, NodeIdentity):
            raise TypeError("identity must be a NodeIdentity")
        if backend is None:
            raise ValueError("backend must not be None")
        if signer is None:
            raise ValueError("signer must not be None")

        self._identity = identity
        self._backend = backend
        self._signer = signer
        self._clock_ms = clock_ms or (lambda: time.time_ns() // 1_000_000)

    @property
    def identity(self) -> NodeIdentity:
        return self._identity

    @staticmethod
    def _canonical_storage_locator(generation_id: str, shard_index: int) -> str:
        """Return the same deterministic key convention used by StorageProcessor."""
        return f"generations/{generation_id}/shards/{shard_index}"

    def store_shard(self, request: StoreShardRequest) -> StoreShardResult:
        """Persist, read back, and sign an acknowledgement for one shard."""
        if not isinstance(request, StoreShardRequest):
            raise TypeError("request must be a StoreShardRequest")

        expected_locator = self._canonical_storage_locator(
            request.generation_id,
            request.shard_index,
        )
        if request.storage_locator != expected_locator:
            raise StorageNodeIntegrityError(
                "storage_locator does not match the canonical shard locator"
            )

        submitted_hash = hashlib.sha256(request.shard_data).hexdigest()
        if submitted_hash != request.shard_hash:
            raise StorageNodeIntegrityError(
                "submitted shard bytes do not match the declared SHA-256 hash"
            )
        if len(request.shard_data) != request.shard_size:
            raise StorageNodeIntegrityError(
                "submitted shard bytes do not match the declared size"
            )

        try:
            stored = self._backend.put(request.storage_locator, request.shard_data)
        except StorageConflictError as exc:
            raise StorageNodeIntegrityError(
                "storage locator already contains different shard data"
            ) from exc
        except StorageIntegrityError as exc:
            raise StorageNodeIntegrityError(
                "storage backend reported an integrity failure"
            ) from exc
        except StorageError as exc:
            raise StorageNodeUnavailableError(
                "node could not persist the submitted shard"
            ) from exc

        if not isinstance(stored, StorageObject):
            raise StorageNodeIntegrityError("backend returned invalid storage metadata")

        if (
            stored.key != request.storage_locator
            or stored.size != request.shard_size
            or stored.sha256 != request.shard_hash
        ):
            raise StorageNodeIntegrityError(
                "backend metadata does not match the submitted shard"
            )

        try:
            persisted_data = self._backend.get(request.storage_locator)
        except StorageNotFoundError as exc:
            raise StorageNodeIntegrityError(
                "backend did not retain the shard after put"
            ) from exc
        except StorageError as exc:
            raise StorageNodeUnavailableError(
                "node could not read back the persisted shard"
            ) from exc

        persisted_hash = hashlib.sha256(persisted_data).hexdigest()
        if (
            persisted_data != request.shard_data
            or len(persisted_data) != request.shard_size
            or persisted_hash != request.shard_hash
        ):
            raise StorageNodeIntegrityError(
                "read-after-write verification failed for the persisted shard"
            )

        issued_at = self._clock_ms()
        fields = StorageAckSigningFields(
            node_id=self._identity.node_id,
            placement_id=request.placement_id,
            generation_id=request.generation_id,
            shard_index=request.shard_index,
            storage_locator=request.storage_locator,
            shard_hash=persisted_hash,
            stored_size=len(persisted_data),
            issued_at=issued_at,
        )
        payload = canonical_storage_ack_payload(fields)

        try:
            signature = self._signer.sign(payload)
        except Exception as exc:
            # Storage has succeeded, but without a signature the node must not
            # claim a completed ACK. A retry is safe because put is idempotent.
            raise StorageNodeUnavailableError(
                "node could not sign the storage acknowledgement"
            ) from exc

        if not isinstance(signature, bytes) or not signature:
            raise StorageNodeIntegrityError(
                "node signer returned an empty or invalid signature"
            )

        return StoreShardResult(
            node_id=fields.node_id,
            placement_id=fields.placement_id,
            generation_id=fields.generation_id,
            shard_index=fields.shard_index,
            storage_locator=fields.storage_locator,
            shard_hash=fields.shard_hash,
            stored_size=fields.stored_size,
            issued_at=fields.issued_at,
            signature=signature,
        )

    def read_shard(self, request: ReadShardRequest) -> ReadShardResult:
        """Read a shard and check the backend's returned metadata.

        This is a local read operation, not a storage-possession proof. The
        network must still verify the shard against its committed hash/root.
        """
        if not isinstance(request, ReadShardRequest):
            raise TypeError("request must be a ReadShardRequest")

        expected_locator = self._canonical_storage_locator(
            request.generation_id,
            request.shard_index,
        )
        if request.storage_locator != expected_locator:
            raise StorageNodeIntegrityError(
                "storage_locator does not match the canonical shard locator"
            )

        try:
            metadata = self._backend.stat(request.storage_locator)
            shard_data = self._backend.get(request.storage_locator)
        except StorageNotFoundError as exc:
            raise StorageNodeShardNotFoundError(
                "requested shard is not present on this node"
            ) from exc
        except StorageIntegrityError as exc:
            raise StorageNodeIntegrityError(
                "storage backend reported an integrity failure while reading shard"
            ) from exc
        except StorageError as exc:
            raise StorageNodeUnavailableError(
                "node could not read the requested shard"
            ) from exc

        if not isinstance(metadata, StorageObject):
            raise StorageNodeIntegrityError(
                "backend returned invalid storage metadata for the requested shard"
            )

        if not isinstance(shard_data, bytes) or not shard_data:
            raise StorageNodeIntegrityError(
                "backend returned empty or invalid shard bytes"
            )

        actual_hash = hashlib.sha256(shard_data).hexdigest()
        if (
            metadata.key != request.storage_locator
            or metadata.size != len(shard_data)
            or metadata.sha256 != actual_hash
        ):
            raise StorageNodeIntegrityError(
                "read shard bytes do not match backend storage metadata"
            )

        return ReadShardResult(
            node_id=self._identity.node_id,
            generation_id=request.generation_id,
            shard_index=request.shard_index,
            shard_data=shard_data,
        )

    def has_shard(
        self,
        generation_id: str,
        shard_index: int,
        storage_locator: str,
    ) -> bool:
        """Check local key existence without reading or proving shard contents."""
        request = ReadShardRequest(
            generation_id=generation_id,
            shard_index=shard_index,
            storage_locator=storage_locator,
        )
        expected_locator = self._canonical_storage_locator(
            request.generation_id,
            request.shard_index,
        )
        if request.storage_locator != expected_locator:
            raise StorageNodeIntegrityError(
                "storage_locator does not match the canonical shard locator"
            )

        try:
            exists = self._backend.exists(request.storage_locator)
        except StorageNotFoundError:
            return False
        except StorageIntegrityError as exc:
            raise StorageNodeIntegrityError(
                "storage backend reported an integrity failure during existence check"
            ) from exc
        except StorageError as exc:
            raise StorageNodeUnavailableError(
                "node could not check local shard existence"
            ) from exc

        if not isinstance(exists, bool):
            raise StorageNodeIntegrityError(
                "storage backend returned an invalid existence result"
            )
        return exists
