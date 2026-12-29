import datetime
import hashlib
import math
import uuid

import pytest

from plan.scrape import snapshot
from plan.scrape._encoding import json_bytes, request_id


def test_model_encoding_preserves_canonical_bytes_not_model_field_order():
    model = snapshot.Payload(data={"z": "blå", "a": 1})
    expected = """{
  "data": {
    "a": 1,
    "z": "blå"
  },
  "error": null,
  "metadata": {}
}
""".encode()
    assert json_bytes(model) == expected
    assert json_bytes(model.model_dump(mode="json")) == expected


def test_request_identity_ignores_nested_key_insertion_order():
    first = {"z": {"b": 2, "a": 1}, "a": [False, 1, None]}
    second = {"a": [False, 1, None], "z": {"a": 1, "b": 2}}
    assert json_bytes(first) == json_bytes(second)
    assert request_id(first) == request_id(second)
    assert request_id(first) == hashlib.sha256(json_bytes(first)).hexdigest()
    assert request_id({"value": True}) != request_id({"value": 1})


def test_model_encoding_uses_json_compatible_timestamps_and_identifiers():
    result = snapshot.CaptureResult(
        run_id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
        request={"a": 1},
        fetched_at=datetime.datetime(2030, 1, 1, tzinfo=datetime.UTC),
        status=snapshot.ResultStatus.SUCCESS,
        payload=snapshot.Payload(data=None),
    )
    assert json_bytes(result) == json_bytes(result.model_dump(mode="json"))
    assert b'"fetched_at": "2030-01-01T00:00:00Z"' in json_bytes(result)


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf])
def test_non_finite_numbers_are_not_archive_json(value):
    with pytest.raises(ValueError):
        json_bytes({"value": value})
