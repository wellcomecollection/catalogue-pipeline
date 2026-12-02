"""FOLIO location types and labels as pipeline models.

The rules live in the shared ``folio_inventory`` package, so the items API resolves a
live item's location type as the transform does.
"""

from dataclasses import dataclass

from folio_inventory import locations
from folio_inventory.locations import BOUND_WITH_CODES

from adapters.extractors.oai_pmh.folio.enrichment.models import (
    FolioEnrichedItem,
    FolioLocation,
)
from models.pipeline.location import (
    ClosedStores,
    LocationType,
    OnExhibition,
    OpenShelves,
)

__all__ = [
    "BOUND_WITH_CODES",
    "ResolvedLocation",
    "resolve_location",
    "resolve_locations",
]

LOCATION_TYPES = {t.id: t for t in (ClosedStores, OpenShelves, OnExhibition)}


@dataclass(frozen=True)
class ResolvedLocation:
    location_type: LocationType
    label: str


def _with_location_type(
    resolved: locations.ResolvedLocation | None,
) -> ResolvedLocation | None:
    """The package's location with its type id swapped for the pipeline's LocationType."""
    if resolved is None:
        return None
    return ResolvedLocation(LOCATION_TYPES[resolved.location_type], resolved.label)


def resolve_location(
    location: FolioLocation | None, **log_context: str
) -> ResolvedLocation | None:
    """The type and label of a FOLIO location; log_context identifies its record in warnings."""
    return _with_location_type(locations.resolve_location(location, **log_context))


def resolve_locations(
    items: list[FolioEnrichedItem],
) -> dict[str, ResolvedLocation | None]:
    """Resolve every item's location by item id, applying the bound-with fallback."""
    return {
        item_id: _with_location_type(resolved)
        for item_id, resolved in locations.resolve_locations(items).items()
    }
