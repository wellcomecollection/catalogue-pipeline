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
COULD_NOT_REACH_FOLIO = "Could not reach FOLIO"
MAPPING_CONFIGURATION_ERROR = "Mapping configuration error"
_FOLIO_SERVER_ERROR = "FOLIO server error"
_UNEXPECTED_ERROR = "Unexpected error"

# Reasons that say nothing about the record itself: FOLIO was unreachable or
# failed, or the sync went wrong. In an outage every record lands under one of
# these, and editing the records in Collections would not help.
_NOT_ABOUT_THE_RECORD = (
    COULD_NOT_REACH_FOLIO,
    _FOLIO_SERVER_ERROR,
    _UNEXPECTED_ERROR,
    MAPPING_CONFIGURATION_ERROR,
)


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


def is_about_the_record(reason: str | None) -> bool:
    """Whether fixing the record in Collections could clear this failure.

    A failure with no recorded reason counts as about the record, as it did
    before reasons were recorded.
    """
    return not (reason or "").startswith(_NOT_ABOUT_THE_RECORD)


def reason_for_exception(exc: BaseException) -> str:
    """The reason a FOLIO write or lookup failed."""
    if isinstance(exc, FolioHttpError):
        verb = _VERB_BY_METHOD.get(exc.method, exc.method.lower())
        record = _record_named_by(exc.path)
        if exc.status >= 500:
            return f"{_FOLIO_SERVER_ERROR} ({exc.status}) trying to {verb} the {record}"
        reason = f"FOLIO refused to {verb} the {record} ({exc.status})"
        if exc.messages:
            reason += f": {_without_record_values(exc.messages[0])}"
        return reason
    if isinstance(exc, httpx.TransportError):
        return COULD_NOT_REACH_FOLIO
    detail = _without_record_values(str(exc)) or type(exc).__name__
    return f"{_UNEXPECTED_ERROR}: {detail}"
