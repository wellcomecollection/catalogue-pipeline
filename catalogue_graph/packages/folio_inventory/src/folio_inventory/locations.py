"""FOLIO item location type and label, per docs/folio/location-mapping.md (platform#6584).

Types are the catalogue's location type ids; each consumer maps them onto its own models.
"""

from collections.abc import Iterable
from dataclasses import dataclass

import structlog

from folio_inventory.models import FolioEnrichedItem, FolioLocation

logger = structlog.get_logger(__name__)

CLOSED_STORES = "closed-stores"
OPEN_SHELVES = "open-shelves"
ON_EXHIBITION = "on-exhibition"

# The catalogue's label for closed stores, used in place of the FOLIO location's name.
CLOSED_STORES_LABEL = "Closed stores"

# Typed by library, so a location added to one of these libraries needs no change here.
LIBRARY_LOCATION_TYPES: dict[str, str] = {
    "Closed stores": CLOSED_STORES,
    "Offsite (DS)": CLOSED_STORES,
    "Open shelves": OPEN_SHELVES,
    "On Exhibition": ON_EXHIBITION,
}

# Exceptions to the library rule, keyed on code because several locations were renamed.
CODE_LOCATION_TYPES: dict[str, str] = {
    "DIGITISATION": CLOSED_STORES,
    "axce": CLOSED_STORES,
    "axcc": CLOSED_STORES,
    "hicon": CLOSED_STORES,
}
NO_LOCATION_CODES = frozenset({"none", "migration", "elro", "ILL", "ACQL", "enhal"})

# "Bound in above" and "contained in above": typed from the instance's other items.
BOUND_WITH_CODES = frozenset({"bwith", "cwith"})


@dataclass(frozen=True)
class ResolvedLocation:
    location_type: str
    label: str


def is_bound_with(item: FolioEnrichedItem) -> bool:
    location = item.effective_location
    return location is not None and location.code in BOUND_WITH_CODES


def resolve_own_location(item: FolioEnrichedItem) -> ResolvedLocation | None:
    """The type and label of an item's effective location."""
    return resolve_location(item.effective_location, item_id=item.id)


def resolve_location(
    location: FolioLocation | None, **log_context: str
) -> ResolvedLocation | None:
    """The type and label of a FOLIO location; log_context identifies its record in warnings."""
    if location is None or location.code in NO_LOCATION_CODES:
        return None

    location_type = CODE_LOCATION_TYPES.get(
        location.code
    ) or LIBRARY_LOCATION_TYPES.get(location.library_name or "")
    if location_type is None:
        logger.warning(
            "Unmapped FOLIO location",
            **log_context,
            location_code=location.code,
            library=location.library_name,
        )
        return None

    if location_type == CLOSED_STORES:
        return ResolvedLocation(location_type, CLOSED_STORES_LABEL)
    if location.name is None:
        logger.warning(
            "FOLIO location has no name", **log_context, location_code=location.code
        )
        return None
    return ResolvedLocation(location_type, location.name)


def bound_with_location(
    own_locations: Iterable[ResolvedLocation | None],
) -> ResolvedLocation | None:
    """The one location shared by the instance's other items, as Sierra does per bib.

    Items without a location are ignored; if the rest disagree there is no location.
    """
    candidates = {loc for loc in own_locations if loc is not None}
    if len(candidates) == 1:
        return next(iter(candidates))
    if candidates:
        logger.warning(
            "Bound-with item has ambiguous host locations",
            locations=sorted((loc.location_type, loc.label) for loc in candidates),
        )
    return None


def resolve_locations(
    items: list[FolioEnrichedItem],
) -> dict[str, ResolvedLocation | None]:
    """Resolve every item's location by item id, applying the bound-with fallback."""
    bound_with = [i for i in items if is_bound_with(i)]
    own = {i.id: resolve_own_location(i) for i in items if not is_bound_with(i)}
    host = bound_with_location(own.values()) if bound_with else None
    return own | {i.id: host for i in bound_with}
