"""Network-side authentication and verification of storage-node evidence.

This service verifies node statements but never writes metadata. Callers may
persist the returned StorageReceipt and advance ShardPlacement only after a
verification method returns successfully.
"""

from __future__ import annotations

import base64
from collections.abc import Mapping
from dataclasses import asdict
import time
from typing import Callable, Protocol
from uuid import uuid4

from engram.challenge.models import ChallengeResponse, StorageChallenge
from engram.metadata.physical.models import (
    GenerationShard,
    PlacementStatus,
    ReceiptType,
    ShardPlacement,
    StorageReceipt,
)
from engram.processing.storage.nodes.models import StoreShardResult
from engram.processing.storage.nodes.signing import (
    ChallengeResponseSigningFields,
    StorageAckSigningFields,
    canonical_challenge_response_payload,
    canonical_json_bytes,
    canonical_storage_ack_payload,
    verify_node_signature,
)
from engram.zk.shard_post.verifier import ShardPoStVerifier, ShardPoStVerifierError


class StorageReceiptVerificationError(RuntimeError):
    """Base error for rejected or unverifiable storage-node evidence."""


class StorageNodePublicKeyNotFoundError(StorageReceiptVerificationError):
    """No trusted public key is registered for the claimed storage node."""


class StorageNodeSignatureError(StorageReceiptVerificationError):
    """The storage-node signature is invalid or its payload is malformed."""


class StorageEvidenceBindingError(StorageReceiptVerificationError):
    """Evidence does not describe the supplied placement/challenge/shard."""


class StorageProofInvalidError(StorageReceiptVerificationError):
    """The Groth16 proof is well-formed but cryptographically invalid."""


class StorageProofVerificationError(StorageReceiptVerificationError):
    """The Groth16 verifier could not complete verification."""


class NodePublicKeyProvider(Protocol):
    """Resolves a trusted raw Ed25519 public key for a node identity."""

    def get_public_key(self, node_id: str) -> bytes | None:
        ...


class MappingNodePublicKeyProvider:
    """Immutable-in-practice adapter for a Network-owned node-key mapping.

    The mapping must come from a trusted Network registry, not from the
    untrusted response being verified.
    """

    def __init__(self, public_keys: Mapping[str, bytes]) -> None:
        if not isinstance(public_keys, Mapping):
            raise TypeError("public_keys must be a mapping")
        copied: dict[str, bytes] = {}
        for node_id, public_key in public_keys.items():
            if not isinstance(node_id, str) or not node_id:
                raise ValueError("public key registry contains an invalid node_id")
            if not isinstance(public_key, bytes) or len(public_key) != 32:
                raise ValueError(
                    f"public key for node {node_id!r} must be 32 raw Ed25519 bytes"
                )
            copied[node_id] = bytes(public_key)
        self._public_keys = copied

    def get_public_key(self, node_id: str) -> bytes | None:
        return self._public_keys.get(node_id)


class StorageReceiptVerifier:
    """Verify STORAGE_ACK and STORAGE_VERIFICATION evidence from storage nodes.

    ACK verification authenticates the node's initial persistence statement.
    PoSt verification authenticates a challenge-bound Groth16 proof. Neither
    method mutates repositories or placement state; each returns a validated,
    append-only StorageReceipt for the caller to persist in a MetadataBatch.
    """

    def __init__(
        self,
        node_public_keys: NodePublicKeyProvider | Mapping[str, bytes],
        shard_post_verifier: ShardPoStVerifier,
        *,
        clock_ms: Callable[[], int] | None = None,
        max_future_skew_ms: int = 30_000,
    ) -> None:
        if isinstance(node_public_keys, Mapping):
            node_public_keys = MappingNodePublicKeyProvider(node_public_keys)
        if not callable(getattr(node_public_keys, "get_public_key", None)):
            raise TypeError("node_public_keys must provide get_public_key(node_id)")
        if shard_post_verifier is None or not callable(
            getattr(shard_post_verifier, "verify", None)
        ):
            raise TypeError("shard_post_verifier must provide verify(challenge, response)")
        if clock_ms is not None and not callable(clock_ms):
            raise TypeError("clock_ms must be callable")
        if (
            not isinstance(max_future_skew_ms, int)
            or isinstance(max_future_skew_ms, bool)
            or max_future_skew_ms < 0
        ):
            raise ValueError("max_future_skew_ms must be a non-negative integer")
        self._keys = node_public_keys
        self._post_verifier = shard_post_verifier
        self._clock_ms = clock_ms or (lambda: time.time_ns() // 1_000_000)
        self._max_future_skew_ms = max_future_skew_ms

    def verify_storage_ack(
        self,
        placement: ShardPlacement,
        shard: GenerationShard,
        acknowledgement: StoreShardResult,
    ) -> StorageReceipt:
        """Authenticate an ACK and convert it into a persistable receipt."""
        self._require_models(placement, shard)
        if not isinstance(acknowledgement, StoreShardResult):
            raise TypeError("acknowledgement must be a StoreShardResult")
        if placement.status is not PlacementStatus.PENDING:
            raise StorageEvidenceBindingError(
                "STORAGE_ACK can only be verified for a PENDING placement"
            )
        self._validate_shard_matches_placement(placement, shard)

        expected = {
            "node_id": placement.storage_node_id,
            "placement_id": placement.placement_id,
            "generation_id": placement.generation_id,
            "shard_index": placement.shard_index,
            "storage_locator": placement.storage_locator,
            "shard_hash": shard.shard_hash.hex(),
            "stored_size": shard.shard_size,
        }
        for field, value in expected.items():
            if getattr(acknowledgement, field) != value:
                raise StorageEvidenceBindingError(
                    f"storage ACK {field} does not match Placement/GenerationShard"
                )
        self._validate_timestamp(
            acknowledgement.issued_at,
            not_before=placement.created_at,
            description="storage ACK",
        )

        fields = StorageAckSigningFields(
            node_id=acknowledgement.node_id,
            placement_id=acknowledgement.placement_id,
            generation_id=acknowledgement.generation_id,
            shard_index=acknowledgement.shard_index,
            storage_locator=acknowledgement.storage_locator,
            shard_hash=acknowledgement.shard_hash,
            stored_size=acknowledgement.stored_size,
            issued_at=acknowledgement.issued_at,
        )
        payload = canonical_storage_ack_payload(fields)
        self._verify_signature(
            acknowledgement.node_id, payload, acknowledgement.signature
        )

        evidence = {
            "schema_version": 1,
            "receipt_type": ReceiptType.STORAGE_ACK.value,
            "fields": asdict(fields),
            "signature": base64.b64encode(acknowledgement.signature).decode("ascii"),
        }
        return self._make_receipt(
            placement,
            shard,
            ReceiptType.STORAGE_ACK,
            acknowledgement.issued_at,
            evidence,
        )

    def verify_storage_challenge_response(
        self,
        placement: ShardPlacement,
        shard: GenerationShard,
        challenge: StorageChallenge,
        response: ChallengeResponse,
    ) -> StorageReceipt:
        """Authenticate a signed challenge response and verify its Groth16 proof."""
        self._require_models(placement, shard)
        if not isinstance(challenge, StorageChallenge):
            raise TypeError("challenge must be a StorageChallenge")
        if not isinstance(response, ChallengeResponse):
            raise TypeError("response must be a ChallengeResponse")
        if placement.status is not PlacementStatus.STORED:
            raise StorageEvidenceBindingError(
                "STORAGE_VERIFICATION requires a STORED placement"
            )
        self._validate_shard_matches_placement(placement, shard)

        expected = {
            "node_id": placement.storage_node_id,
            "generation_id": placement.generation_id,
            "shard_index": placement.shard_index,
        }
        for field, value in expected.items():
            if getattr(challenge, field) != value:
                raise StorageEvidenceBindingError(
                    f"challenge {field} does not match Placement"
                )
        self._validate_timestamp(
            challenge.issued_at,
            not_before=placement.stored_at or placement.created_at,
            description="storage challenge",
        )
        response_bindings = {
            "node_id": challenge.node_id,
            "challenge_id": challenge.challenge_id,
            "generation_id": challenge.generation_id,
            "shard_index": challenge.shard_index,
            "chunk_index": challenge.chunk_index,
        }
        for field, value in response_bindings.items():
            if getattr(response, field) != value:
                raise StorageEvidenceBindingError(
                    f"challenge response {field} does not match issued challenge"
                )
        self._validate_timestamp(
            response.issued_at,
            not_before=challenge.issued_at,
            description="challenge response",
        )

        fields = ChallengeResponseSigningFields(
            node_id=response.node_id,
            challenge_id=response.challenge_id,
            generation_id=response.generation_id,
            shard_index=response.shard_index,
            chunk_index=response.chunk_index,
            public_inputs=response.public_inputs,
            proof=response.proof,
            issued_at=response.issued_at,
        )
        try:
            payload = canonical_challenge_response_payload(challenge, fields)
        except Exception as exc:
            raise StorageEvidenceBindingError(
                "challenge response cannot be canonically bound to its challenge"
            ) from exc
        self._verify_signature(response.node_id, payload, response.signature)

        try:
            valid = self._post_verifier.verify(challenge, response)
        except ShardPoStVerifierError as exc:
            raise StorageProofVerificationError(
                "Groth16 proof verification could not be completed"
            ) from exc
        except Exception as exc:
            raise StorageProofVerificationError(
                "unexpected failure in Groth16 proof verifier"
            ) from exc
        if valid is not True:
            raise StorageProofInvalidError("storage challenge Groth16 proof is invalid")

        evidence = {
            "schema_version": 1,
            "receipt_type": ReceiptType.STORAGE_VERIFICATION.value,
            "challenge": {
                "challenge_id": challenge.challenge_id,
                "node_id": challenge.node_id,
                "generation_id": challenge.generation_id,
                "global_root": challenge.global_root,
                "epoch": challenge.epoch,
                "block_id": challenge.block_id,
                "shard_index": challenge.shard_index,
                "chunk_index": challenge.chunk_index,
                "issued_at": challenge.issued_at,
            },
            "response": {
                "node_id": response.node_id,
                "challenge_id": response.challenge_id,
                "generation_id": response.generation_id,
                "shard_index": response.shard_index,
                "chunk_index": response.chunk_index,
                "public_inputs": dict(response.public_inputs),
                "proof": dict(response.proof),
                "issued_at": response.issued_at,
                "signature": base64.b64encode(response.signature).decode("ascii"),
            },
        }
        return self._make_receipt(
            placement,
            shard,
            ReceiptType.STORAGE_VERIFICATION,
            response.issued_at,
            evidence,
        )

    def _verify_signature(self, node_id: str, payload: bytes, signature: bytes) -> None:
        public_key = self._keys.get_public_key(node_id)
        if public_key is None:
            raise StorageNodePublicKeyNotFoundError(
                f"no trusted public key registered for node {node_id!r}"
            )
        if not verify_node_signature(public_key, payload, signature):
            raise StorageNodeSignatureError(
                f"invalid Ed25519 signature from node {node_id!r}"
            )

    def _validate_timestamp(
        self,
        issued_at: int,
        *,
        not_before: int,
        description: str,
    ) -> None:
        if issued_at < not_before:
            raise StorageEvidenceBindingError(
                f"{description} timestamp predates its required context"
            )
        now = self._clock_ms()
        if type(now) is not int or now < 0:
            raise StorageReceiptVerificationError(
                "clock_ms must return a non-negative integer Unix timestamp"
            )
        if issued_at > now + self._max_future_skew_ms:
            raise StorageEvidenceBindingError(
                f"{description} timestamp is too far in the future"
            )

    @staticmethod
    def _require_models(placement: ShardPlacement, shard: GenerationShard) -> None:
        if not isinstance(placement, ShardPlacement):
            raise TypeError("placement must be a ShardPlacement")
        if not isinstance(shard, GenerationShard):
            raise TypeError("shard must be a GenerationShard")

    @staticmethod
    def _validate_shard_matches_placement(
        placement: ShardPlacement, shard: GenerationShard
    ) -> None:
        if (
            shard.generation_id != placement.generation_id
            or shard.shard_index != placement.shard_index
        ):
            raise StorageEvidenceBindingError(
                "GenerationShard does not belong to the supplied Placement"
            )

    @staticmethod
    def _make_receipt(
        placement: ShardPlacement,
        shard: GenerationShard,
        receipt_type: ReceiptType,
        issued_at: int,
        evidence: Mapping[str, object],
    ) -> StorageReceipt:
        return StorageReceipt(
            receipt_id=str(uuid4()),
            placement_id=placement.placement_id,
            generation_id=placement.generation_id,
            shard_index=placement.shard_index,
            storage_node_id=placement.storage_node_id,
            receipt_type=receipt_type,
            shard_hash=shard.shard_hash,
            stored_size=shard.shard_size,
            issued_at=issued_at,
            receipt_data=canonical_json_bytes(evidence),
        )
