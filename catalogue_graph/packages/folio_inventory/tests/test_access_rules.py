from folio_inventory.access_rules import AccessResult, FolioItemData, evaluate, notes
from folio_inventory.locations import CLOSED_STORES
from folio_inventory.models import FolioEnrichedItem


def item(**fields: object) -> FolioEnrichedItem:
    return FolioEnrichedItem.model_validate({"id": "i1", **fields})


def test_results_are_plain_catalogue_types() -> None:
    data = FolioItemData(
        item_status="Available",
        statistical_code="ONLINE REQUEST",
        loan_type="Can circulate",
        location_type=CLOSED_STORES,
    )

    assert evaluate(data) == AccessResult(
        method="OnlineRequest", status="Open", note=None
    )


def test_an_item_matching_no_row_reaches_the_catch_all() -> None:
    result = evaluate(FolioItemData())

    assert (result.method, result.status) == ("NotRequestable", None)


def test_inputs_are_read_from_a_folio_item() -> None:
    folio_item = item(
        status="Available",
        statisticalCodes=[{"code": "MANUAL REQUEST"}, {"code": "SECOND"}],
        permanentLoanType="Can circulate",
        temporaryLoanType="Can't circulate",
        materialType="serial",
        location={"location": {"code": "sgser", "libraryName": "Closed stores"}},
        notes=[{"itemNoteTypeName": "Display note", "note": "Shelved at X"}],
    )

    assert FolioItemData.from_item(folio_item, CLOSED_STORES) == FolioItemData(
        item_status="Available",
        # Only the first statistical code is read.
        statistical_code="MANUAL REQUEST",
        # FOLIO circulation applies the temporary loan type when one is set.
        loan_type="Can't circulate",
        library="Closed stores",
        location_code="sgser",
        location_type=CLOSED_STORES,
        material_type="serial",
        display_note="Shelved at X",
    )


def test_an_item_without_a_location_has_no_location_inputs() -> None:
    data = FolioItemData.from_item(item(status="Available"), CLOSED_STORES)

    assert (data.library, data.location_code) == (None, None)


def test_an_open_request_on_a_closed_stores_item_makes_it_unavailable() -> None:
    data = FolioItemData(
        item_status="Available",
        statistical_code="ONLINE REQUEST",
        location_type=CLOSED_STORES,
        open_request=True,
    )

    result = evaluate(data)

    assert (result.method, result.status) == (
        "NotRequestable",
        "TemporarilyUnavailable",
    )
    assert result.note == notes()["in-use"]


def test_without_an_open_request_the_same_item_is_requestable() -> None:
    data = FolioItemData(
        item_status="Available",
        statistical_code="ONLINE REQUEST",
        location_type=CLOSED_STORES,
    )

    assert evaluate(data).method == "OnlineRequest"


def test_an_open_request_does_not_override_an_earlier_row() -> None:
    # safeguarded comes first in the table, so a safeguarded item stays safeguarded.
    data = FolioItemData(
        item_status="Available",
        statistical_code="SAFEGUARDED",
        location_type=CLOSED_STORES,
        open_request=True,
    )

    assert evaluate(data).status == "Safeguarded"


def test_the_open_request_is_passed_through_from_the_item() -> None:
    assert FolioItemData.from_item(
        item(), CLOSED_STORES, open_request=True
    ).open_request
