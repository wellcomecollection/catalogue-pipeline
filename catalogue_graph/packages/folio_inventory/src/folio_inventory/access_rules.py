"""FOLIO item access conditions, from the decision table in docs/folio/access-conditions (platform#6589).

The rows live in access_rules/rules.csv as data, so a change agreed to the table is a change to that file.
Results are the catalogue's access method and status types; each consumer maps them onto its own models.
"""

import csv
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from folio_inventory.models import FolioEnrichedItem

RULES_DIR = Path(__file__).parent / "access_rules"

INPUT_COLUMNS = (
    "item_status",
    "statistical_code",
    "loan_type",
    "library",
    "location_type",
    "location_code",
    "material_type",
    # Only the items API sets it (platform#6654); the transform can't see open requests.
    "open_request",
)

# Sierra's substrings for a display note about access (SierraItemAccess.scala).
ACCESS_NOTE_HINTS = (
    "unavailable",
    "access",
    "please contact",
    "@wellcomecollection.org",
    "offsite",
    "shelved at",
)
MANUAL_REQUEST_NOTE_HINTS = (
    "needs to be ordered",
    "to view this item",
    "to view it",
    "physical access",
    "physical copy",
    "why you need access",
    "details of your request",
    "to view please contact",
    "if you would like to see",
)


@dataclass(frozen=True)
class FolioItemData:
    item_status: str | None = None
    statistical_code: str | None = None
    loan_type: str | None = None
    library: str | None = None
    location_code: str | None = None
    location_type: str | None = None
    material_type: str | None = None
    open_request: bool = False
    display_note: str | None = None

    @classmethod
    def from_item(
        cls, item: FolioEnrichedItem, location_type: str, *, open_request: bool = False
    ) -> "FolioItemData":
        """The rules' inputs for an item, given its resolved location type."""
        location = item.effective_location
        return cls(
            item_status=item.status,
            statistical_code=item.statistical_codes[0].code
            if item.statistical_codes
            else None,
            # FOLIO circulation applies the temporary loan type when one is set.
            loan_type=item.temporary_loan_type or item.permanent_loan_type,
            library=location.library_name if location else None,
            location_code=location.code if location else None,
            location_type=location_type,
            material_type=item.material_type,
            open_request=open_request,
            display_note=item.display_note,
        )


@dataclass(frozen=True)
class AccessResult:
    # AccessMethod and AccessStatus types, such as "OnlineRequest" and "Open".
    method: str
    status: str | None
    note: str | None


@cache
def rules() -> list[dict[str, str]]:
    with open(RULES_DIR / "rules.csv", newline="") as f:
        return list(csv.DictReader(f))


@cache
def notes() -> dict[str, str]:
    with open(RULES_DIR / "notes.csv", newline="") as f:
        return {row["note"]: row["text"] for row in csv.DictReader(f)}


def _cell_value(data: FolioItemData, column: str) -> str | None:
    value = getattr(data, column)
    # The table writes booleans as true and false.
    return str(value).lower() if isinstance(value, bool) else value


def _matches(rule: dict[str, str], data: FolioItemData) -> bool:
    # A blank cell matches anything.
    return all(
        not rule[column] or _cell_value(data, column) in rule[column].split("|")
        for column in INPUT_COLUMNS
    )


def _contains_any(text: str, hints: tuple[str, ...]) -> bool:
    lowered = text.lower()
    return any(h in lowered for h in hints)


def _rule_note(rule: dict[str, str]) -> str | None:
    # The exhibition text is a staff-only note in FOLIO, so the contact note stands in.
    if rule["note"] == "exhibition":
        return notes()["contact"]
    return notes()[rule["note"]] if rule["note"] else None


def is_access_note(display_note: str) -> bool:
    """Whether a display note is access information, so it belongs on the access condition."""
    return _contains_any(display_note, ACCESS_NOTE_HINTS)


def _access_condition_note(
    rule: dict[str, str], rule_note: str | None, display_note: str | None
) -> str | None:
    """The access condition's note, from the rule's note and the item's display note."""
    if not display_note:
        return rule_note
    if rule["display_note"] == "display-note-wins-if-manual-request" and _contains_any(
        display_note, MANUAL_REQUEST_NOTE_HINTS
    ):
        return display_note
    # condition-note-wins: a display note about access only fills an empty note.
    if is_access_note(display_note):
        return rule_note or display_note
    return rule_note


def evaluate(data: FolioItemData) -> AccessResult:
    """Apply the first matching row; the table ends in a catch-all, so one always matches."""
    rule = next(r for r in rules() if _matches(r, data))
    return AccessResult(
        method=rule["method"],
        status=rule["status"] or None,
        note=_access_condition_note(rule, _rule_note(rule), data.display_note),
    )
