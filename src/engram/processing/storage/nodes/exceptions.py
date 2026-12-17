"""Errors raised by storage-node implementations."""

from engram.processing.exceptions import ProcessingError


class StorageNodeError(ProcessingError):
    """Base class for expected storage-node failures."""


class StorageNodeUnavailableError(StorageNodeError):
    """The requested storage node is unavailable."""


class StorageNodeShardNotFoundError(StorageNodeError):
    """The requested shard is not present on the storage node."""


class StorageNodeIntegrityError(StorageNodeError):
    """Stored shard data does not match its committed metadata."""


class StorageNodeChallengeError(StorageNodeError):
    """The node cannot produce a response for the supplied challenge."""
