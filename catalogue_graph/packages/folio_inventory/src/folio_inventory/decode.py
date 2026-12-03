"""Splits an items-and-holdings response body into its records."""

import json
from typing import Any, cast


def decode_records(text: str) -> list[dict[str, Any]]:
    """The records in a response body.

    The live endpoint streams concatenated JSON objects (``{...}{...}`` with no array
    brackets or delimiters). A JSON array or a single object is accepted too.
    """
    text = text.strip()
    if not text:
        return []
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return _decode_json_stream(text)
    if isinstance(payload, list):
        return cast("list[dict[str, Any]]", payload)
    if isinstance(payload, dict):
        return [payload]
    return []


def _decode_json_stream(text: str) -> list[dict[str, Any]]:
    """Decode a run of JSON objects with no separators (or whitespace/newlines)."""
    decoder = json.JSONDecoder()
    records: list[dict[str, Any]] = []
    idx, length = 0, len(text)
    while idx < length:
        while idx < length and text[idx].isspace():
            idx += 1
        if idx >= length:
            break
        obj, end = decoder.raw_decode(text, idx)
        records.append(obj)
        idx = end
    return records
