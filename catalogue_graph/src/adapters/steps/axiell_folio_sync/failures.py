"""Plain-language reasons for records that failed to sync.

A reason names the cause and leaves out the record's own values (its ids, its
location), so every record that failed for the same cause shares one reason.
The failure summary groups on it, and it is stored on each error entry in the
run report, where it can be searched.
"""

from __future__ import annotations

import re

import httpx

from clients.folio_client import FolioHttpError

# The FOLIO path a request went to, and the record it names in a reason.
_RECORD_BY_PATH = {
    "/inventory/instances": "instance",
    "/holdings-storage/holdings": "holdings",
    "/inventory/items": "item",
}
_VERB_BY_METHOD = {
    "GET": "look up",
    "POST": "create",
    "PUT": "update",
    "DELETE": "delete",
}
_UUID = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I
)
_MAX_MESSAGE = 200

EMPTY_CONTENT = "Harvested record has no content"
UNREADABLE_RECORD = "Record could not be read (malformed MARC XML)"


def _without_record_values(message: str) -> str:
    """A FOLIO message with its record ids removed and its length capped."""
    text = " ".join(_UUID.sub("<id>", message).split())
    if len(text) > _MAX_MESSAGE:
        text = text[: _MAX_MESSAGE - 3] + "..."
    return text


def _record_named_by(path: str) -> str:
    for prefix, record in _RECORD_BY_PATH.items():
        if path.startswith(prefix):
            return record
    return "record"


def reason_for_exception(exc: BaseException) -> str:
    """The reason a FOLIO write or lookup failed."""
    if isinstance(exc, FolioHttpError):
        verb = _VERB_BY_METHOD.get(exc.method, exc.method.lower())
        record = _record_named_by(exc.path)
        if exc.status >= 500:
            return f"FOLIO server error ({exc.status}) trying to {verb} the {record}"
        reason = f"FOLIO refused to {verb} the {record} ({exc.status})"
        if exc.messages:
            reason += f": {_without_record_values(exc.messages[0])}"
        return reason
    if isinstance(exc, httpx.TransportError):
        return "Could not reach FOLIO"
    return f"Unexpected error: {_without_record_values(str(exc)) or type(exc).__name__}"
