"""Canonical uncompressed bytes shared by archive storage and replay."""

import hashlib
import json

import pydantic


def request_id(request: dict[str, pydantic.JsonValue]) -> str:
    return hashlib.sha256(json_bytes(request)).hexdigest()


def json_bytes(data) -> bytes:
    """Keep model and plain-JSON representations byte-identical for archive hashes.

    Pydantic supplies JSON-compatible UUIDs and timestamps, but its direct JSON
    writer does not sort nested keys. Canonical ordering, spacing, UTF-8, and the
    trailing newline are part of existing request IDs and response checksums.
    """
    if isinstance(data, pydantic.BaseModel):
        data = data.model_dump(mode="json")

    return (
        json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
        + "\n"
    ).encode()
