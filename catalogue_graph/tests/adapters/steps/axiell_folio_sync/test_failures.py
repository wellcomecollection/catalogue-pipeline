"""The reason recorded for a failed FOLIO write, and whether it is about the record."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from adapters.steps.axiell_folio_sync.failures import (
    is_about_the_record,
    reason_for_exception,
)
from clients.folio_client import FolioHttpError


def test_folio_error_keeps_the_one_line_summary_and_folio_messages() -> None:
    body = {"errors": [{"message": "Holdings record does not exist"}]}

    error = FolioHttpError("POST", "/inventory/items", 422, body)

    assert str(error) == f"POST /inventory/items failed: 422 {body}"
    assert (error.method, error.status) == ("POST", 422)
    assert error.messages == ["Holdings record does not exist"]


@pytest.mark.parametrize(
    ("data", "messages"),
    [
        ({"message": "Not found"}, ["Not found"]),
        ("  plain text error  ", ["plain text error"]),
        ({}, []),
        (None, []),
    ],
)
def test_folio_error_reads_each_response_shape(data: Any, messages: list[str]) -> None:
    assert FolioHttpError("GET", "/x", 400, data).messages == messages


def test_reason_names_the_request_and_folio_message_without_record_ids() -> None:
    error = FolioHttpError(
        "PUT",
        "/inventory/items/5ae77cf1-e8ee-56d8-8b4e-d1566033581c",
        422,
        {
            "errors": [
                {"message": "Item 5ae77cf1-e8ee-56d8-8b4e-d1566033581c is checked out"}
            ]
        },
    )

    assert reason_for_exception(error) == (
        "FOLIO refused to update the item (422): Item <id> is checked out"
    )


def test_reason_for_a_server_error_or_network_failure() -> None:
    assert reason_for_exception(
        FolioHttpError("POST", "/holdings-storage/holdings", 503, "busy")
    ) == ("FOLIO server error (503) trying to create the holdings")
    assert (
        reason_for_exception(httpx.ConnectError("refused")) == "Could not reach FOLIO"
    )


@pytest.mark.parametrize(
    ("exc", "about_the_record"),
    [
        (httpx.ConnectError("refused"), False),
        (FolioHttpError("POST", "/inventory/items", 503, {}), False),
        (RuntimeError("error"), False),
        (FolioHttpError("POST", "/inventory/items", 422, {}), True),
    ],
)
def test_outage_reasons_are_not_about_the_record(
    exc: BaseException, about_the_record: bool
) -> None:
    # Ties the reasons the sync actually records to the next step chosen.
    assert is_about_the_record(reason_for_exception(exc)) is about_the_record
