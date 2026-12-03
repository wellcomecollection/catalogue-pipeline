from folio_inventory.item_status import ON_ORDER_STATUSES

from adapters.transformers.folio.on_order import ON_ORDER_STATUS_LABELS


def test_every_on_order_status_has_a_label() -> None:
    assert set(ON_ORDER_STATUS_LABELS) == ON_ORDER_STATUSES
