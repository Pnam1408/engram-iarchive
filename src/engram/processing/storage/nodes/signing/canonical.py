"""Canonical encodings used by storage-node signatures.

The binary field encoding is deliberately small and explicit. Do not change it
without introducing a new signature-domain version.
"""

from __future__ import annotations

import json
import struct
from collections.abc import Mapping

from engram.processing.exceptions import InvalidArtifactError

UINT32_MAX = (1 << 32) - 1
UINT64_MAX = (1 << 64) - 1


def encode_bytes(value: bytes) -> bytes:
    if not isinstance(value, bytes):
        raise InvalidArtifactError("value must be bytes")
    if len(value) > UINT32_MAX:
        raise InvalidArtifactError("byte field is too large")
    return struct.pack(">I", len(value)) + value


def encode_string(value: str) -> bytes:
    if not isinstance(value, str) or not value:
        raise InvalidArtifactError("string field must be a non-empty string")
    try:
        raw = value.encode("utf-8", errors="strict")
    except UnicodeEncodeError as exc:
        raise InvalidArtifactError("string field is not valid UTF-8") from exc
    return encode_bytes(raw)


def encode_uint64(value: int) -> bytes:
    if not isinstance(value, int) or isinstance(value, bool):
        raise InvalidArtifactError("integer field must be an integer")
    if value < 0 or value > UINT64_MAX:
        raise InvalidArtifactError("integer field must fit in uint64")
    return struct.pack(">Q", value)


def encode_sha256_hex(value: str) -> bytes:
    if not isinstance(value, str) or len(value) != 64:
        raise InvalidArtifactError("SHA-256 digest must be 64 lowercase hex characters")
    try:
        raw = bytes.fromhex(value)
    except ValueError as exc:
        raise InvalidArtifactError("invalid SHA-256 digest") from exc
    if len(raw) != 32 or value != value.lower():
        raise InvalidArtifactError("SHA-256 digest must be lowercase 64-character hex")
    return raw


def _validate_json_value(value: object, path: str = "value") -> None:
    # Exact types intentionally reject subclasses and floats. Cryptographic
    # payloads should not depend on float formatting or custom encoders.
    if value is None or type(value) in (str, bool, int):
        return
    if type(value) is list:
        for index, item in enumerate(value):
            _validate_json_value(item, f"{path}[{index}]")
        return
    if type(value) is dict:
        for key, item in value.items():
            if type(key) is not str or not key:
                raise InvalidArtifactError(f"{path} contains a non-string or empty key")
            _validate_json_value(item, f"{path}.{key}")
        return
    raise InvalidArtifactError(
        f"{path} contains unsupported canonical JSON type: {type(value).__name__}"
    )


def canonical_json_bytes(value: Mapping[str, object]) -> bytes:
    """Serialize a JSON-compatible mapping deterministically.

    Supported values are dict/list/string/integer/boolean/null. Floats, tuples,
    custom objects and non-string mapping keys are rejected.
    """
    if not isinstance(value, Mapping):
        raise InvalidArtifactError("canonical JSON value must be a mapping")
    materialized = dict(value)
    _validate_json_value(materialized)
    try:
        return json.dumps(
            materialized,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise InvalidArtifactError("value cannot be canonically JSON-encoded") from exc
