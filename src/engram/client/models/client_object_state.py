from dataclasses import dataclass

from engram.metadata.logical.models import ChunkRef, Version

from .client_pending_version import ClientPendingVersion


@dataclass(frozen=True, slots=True)
class ClientObjectState:
    """Client's committed snapshot plus its accepted, ordered pending Version chain."""

    object_id: str
    committed_head_version: Version | None
    committed_chunk_refs: tuple[ChunkRef, ...]
    pending_versions: tuple[ClientPendingVersion, ...]
    revision: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.object_id, str):
            raise TypeError("object_id must be a string")
        if not self.object_id:
            raise ValueError("object_id must not be empty")
        if self.committed_head_version is not None:
            if not isinstance(self.committed_head_version, Version):
                raise TypeError("committed_head_version must be a Version or None")
            if self.committed_head_version.object_id != self.object_id:
                raise ValueError("committed_head_version belongs to another Object")
        if not isinstance(self.committed_chunk_refs, tuple):
            raise TypeError("committed_chunk_refs must be a tuple")
        if not isinstance(self.pending_versions, tuple):
            raise TypeError("pending_versions must be a tuple")

        if isinstance(self.revision, bool) or not isinstance(self.revision, int):
            raise TypeError("revision must be an integer")
        if self.revision < 0:
            raise ValueError("revision must be non-negative")

        self._validate_chunk_refs(self.committed_chunk_refs, "committed_chunk_refs")

        committed_sequence = (
            self.committed_head_version.sequence
            if self.committed_head_version is not None
            else 0
        )
        previous_version = self.committed_head_version
        previous_accepted_at: int | None = None

        for index, pending in enumerate(self.pending_versions):
            if not isinstance(pending, ClientPendingVersion):
                raise TypeError(
                    "pending_versions must contain ClientPendingVersion instances"
                )

            if (
                previous_accepted_at is not None
                and pending.accepted_at < previous_accepted_at
            ):
                raise ValueError(
                    "pending Version acceptance timestamps must be non-decreasing"
                )

            version = pending.version
            if version.object_id != self.object_id:
                raise ValueError("pending Version belongs to another Object")
            expected_sequence = committed_sequence + index + 1
            if version.sequence != expected_sequence:
                raise ValueError(
                    "pending Version sequences must be contiguous after committed head"
                )

            expected_parent_id = (
                previous_version.version_id if previous_version else None
            )
            if version.parent_version_id != expected_parent_id:
                raise ValueError(
                    "pending Version parent must reference the preceding logical head"
                )

            self._validate_chunk_refs(
                pending.resulting_chunk_refs,
                f"pending_versions[{index}].resulting_chunk_refs",
            )
            previous_version = version
            previous_accepted_at = pending.accepted_at

    @staticmethod
    def _validate_chunk_refs(refs: tuple[ChunkRef, ...], field_name: str) -> None:
        for ref in refs:
            if not isinstance(ref, ChunkRef):
                raise TypeError(f"{field_name} must contain only ChunkRef instances")
        ref_ids = [ref.chunk_ref_id for ref in refs]
        order_keys = [ref.order_key for ref in refs]
        if len(ref_ids) != len(set(ref_ids)):
            raise ValueError(f"{field_name} contains duplicate chunk_ref_id")
        if len(order_keys) != len(set(order_keys)):
            raise ValueError(f"{field_name} contains duplicate order_key")
        if order_keys != sorted(order_keys):
            raise ValueError(f"{field_name} must be ordered by order_key")

    @property
    def logical_head_version(self) -> Version | None:
        if self.pending_versions:
            return self.pending_versions[-1].version
        return self.committed_head_version

    @property
    def logical_head_chunk_refs(self) -> tuple[ChunkRef, ...]:
        if self.pending_versions:
            return self.pending_versions[-1].resulting_chunk_refs
        return self.committed_chunk_refs

    @property
    def logical_head_sequence(self) -> int:
        head = self.logical_head_version
        return head.sequence if head is not None else 0
