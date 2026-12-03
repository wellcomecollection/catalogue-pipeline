"""Which FOLIO items are shown and which are still on order (platform#6778, platform#6798)."""

from folio_inventory.models import FolioEnrichedItem

# An item created by a FOLIO order starts at On order and moves to In process when
# received. Matched exactly: "In process (non-requestable)" is a digitisation status.
ON_ORDER_STATUSES = frozenset({"On order", "In process"})
# FOLIO's status for an ordered item whose order was closed before it arrived.
ORDER_CLOSED_STATUS = "Order closed"


def is_shown(item: FolioEnrichedItem) -> bool:
    # Suppressed items and items that will never arrive are not shown.
    return not item.suppress_from_discovery and item.status != ORDER_CLOSED_STATUS


def is_on_order(item: FolioEnrichedItem) -> bool:
    """Still being acquired, so its location and access condition don't apply yet."""
    return item.status in ON_ORDER_STATUSES


def shelved_items(items: list[FolioEnrichedItem]) -> list[FolioEnrichedItem]:
    """The items whose locations are typed, and so the ones a bound-with item's host is chosen from."""
    return [item for item in items if is_shown(item) and not is_on_order(item)]
