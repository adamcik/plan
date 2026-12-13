"""Canonical uncompressed bytes shared by archive storage and replay."""

import hashlib
import json

import pydantic


def request_id(request: dict[str, pydantic.JsonValue]) -> str:
    return hashlib.sha256(json_bytes(request)).hexdigest()


def json_bytes(data) -> bytes:
    if isinstance(data, pydantic.BaseModel):
        data = data.model_dump(mode="json")

    return (
        json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
        + "\n"
    ).encode()
