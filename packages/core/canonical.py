"""Canonical JSON, digests and bounded strict parsing shared by every process."""

import hashlib
import json
import re

SCHEMA = 1
MAX_JSON_BYTES = 1_048_576
_DIGEST = re.compile(r"[0-9a-f]{64}")


def canonical_json(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode("ascii")


def digest(value: object) -> str:
    return hashlib.sha256(canonical_json(value)).hexdigest()


def is_digest(value: object) -> bool:
    return isinstance(value, str) and _DIGEST.fullmatch(value) is not None


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError(f"Duplicate JSON field {key!r}")
        fields[key] = value
    return fields


def _reject_constant(name: str) -> object:
    raise ValueError(f"JSON constant {name} is not allowed")


def parse_json_object(data: bytes) -> dict:
    """Parse one bounded JSON object, rejecting duplicate fields and non-finite numbers."""
    if len(data) > MAX_JSON_BYTES:
        raise ValueError("JSON exceeds the local evidence size limit")
    try:
        value = json.loads(data, object_pairs_hook=_unique_fields, parse_constant=_reject_constant)
    except RecursionError:
        raise ValueError("JSON exceeds the local nesting limit") from None
    if not isinstance(value, dict):
        raise ValueError("Expected a JSON object")
    return value
