from uuid import UUID


def validate_non_empty_string(value: str, field: str) -> None:
    if not isinstance(value, str):
        raise TypeError(f"{field} must be a string")
    if not value.strip():
        raise ValueError(f"{field} must not be empty")


def validate_uuid4(value: str, field: str) -> None:
    validate_non_empty_string(value, field)

    try:
        parsed = UUID(value)
    except (ValueError, AttributeError, TypeError) as exc:
        raise ValueError(f"{field} must be a valid UUID") from exc

    if parsed.version != 4:
        raise ValueError(f"{field} must be a UUIDv4")
