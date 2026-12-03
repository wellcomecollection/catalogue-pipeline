import pytest
from folio_inventory.locations import (
    CLOSED_STORES,
    CLOSED_STORES_LABEL,
    ON_EXHIBITION,
    OPEN_SHELVES,
    ResolvedLocation,
    resolve_locations,
)
from folio_inventory.models import FolioEnrichedItem
from pydantic import ValidationError


def item(item_id: str, location: dict | None) -> FolioEnrichedItem:
    return FolioEnrichedItem.model_validate(
        {"id": item_id, "location": {"location": location or {}}}
    )


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        (
            {
                "code": "sgser",
                "name": "Closed stores journals",
                "libraryName": "Closed stores",
            },
            ResolvedLocation(CLOSED_STORES, CLOSED_STORES_LABEL),
        ),
        (
            {"code": "harop", "name": "Deep store", "libraryName": "Offsite (DS)"},
            ResolvedLocation(CLOSED_STORES, CLOSED_STORES_LABEL),
        ),
        (
            {
                "code": "wgmem",
                "name": "Medical collection",
                "libraryName": "Open shelves",
            },
            ResolvedLocation(OPEN_SHELVES, "Medical collection"),
        ),
        (
            {"code": "exhib", "name": "Exhibition", "libraryName": "On Exhibition"},
            ResolvedLocation(ON_EXHIBITION, "Exhibition"),
        ),
        (
            {"code": "DIGITISATION", "libraryName": "Somewhere else"},
            ResolvedLocation(CLOSED_STORES, CLOSED_STORES_LABEL),
        ),
        ({"code": "none", "libraryName": "Closed stores"}, None),
        ({"code": "xxxxx", "name": "Unknown", "libraryName": "Unknown library"}, None),
        (None, None),
    ],
    ids=[
        "closed-stores",
        "deepstore",
        "open-shelves",
        "on-exhibition",
        "by-code",
        "no-location-code",
        "unmapped",
        "unresolved",
    ],
)
def test_location_types(
    location: dict | None, expected: ResolvedLocation | None
) -> None:
    assert resolve_locations([item("i1", location)]) == {"i1": expected}


def test_a_bound_with_item_takes_its_hosts_shared_location() -> None:
    items = [
        item(
            "host",
            {
                "code": "wgmem",
                "name": "Medical collection",
                "libraryName": "Open shelves",
            },
        ),
        item("bound", {"code": "bwith", "libraryName": "Closed stores"}),
    ]

    assert resolve_locations(items)["bound"] == ResolvedLocation(
        OPEN_SHELVES, "Medical collection"
    )


def test_a_location_without_a_code_does_not_parse() -> None:
    # The items API relies on this matching the enrichment's validation.
    with pytest.raises(ValidationError):
        item("i1", {"name": "No code", "libraryName": "Closed stores"})
