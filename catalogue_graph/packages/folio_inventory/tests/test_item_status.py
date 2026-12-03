import pytest
from folio_inventory.item_status import is_on_order, is_shown, shelved_items
from folio_inventory.models import FolioEnrichedItem


def item(item_id: str = "i1", **fields: object) -> FolioEnrichedItem:
    return FolioEnrichedItem.model_validate({"id": item_id, **fields})


@pytest.mark.parametrize(
    ("fields", "shown"),
    [
        ({"status": "Available"}, True),
        ({"status": "Available", "suppressFromDiscovery": True}, False),
        ({"status": "Order closed"}, False),
        ({"status": "On order"}, True),
    ],
    ids=["available", "suppressed", "order-closed", "on-order"],
)
def test_suppressed_and_order_closed_items_are_not_shown(
    fields: dict, shown: bool
) -> None:
    assert is_shown(item(**fields)) is shown


@pytest.mark.parametrize(
    ("status", "on_order"),
    [
        ("On order", True),
        ("In process", True),
        # A digitisation status, not an acquisitions one.
        ("In process (non-requestable)", False),
        ("Available", False),
    ],
)
def test_on_order_statuses_are_matched_exactly(status: str, on_order: bool) -> None:
    assert is_on_order(item(status=status)) is on_order


def test_shelved_items_leave_out_hidden_and_on_order_items() -> None:
    items = [
        item("shelved", status="Available"),
        item("suppressed", status="Available", suppressFromDiscovery=True),
        item("closed", status="Order closed"),
        item("ordered", status="On order"),
    ]

    assert [i.id for i in shelved_items(items)] == ["shelved"]
