"""FOLIO item access conditions as pipeline models.

The decision table and its matching live in the shared ``folio_inventory`` package, so
the items API decides a live item's access condition as the transform does.
"""

from typing import cast

from folio_inventory import access_rules
from folio_inventory.access_rules import (
    INPUT_COLUMNS,
    FolioItemData,
    is_access_note,
    notes,
    rules,
)

from models.pipeline.access_condition import AccessCondition
from models.pipeline.access_method import AccessMethod, AccessMethodValue
from models.pipeline.access_status import AccessStatus, AccessStatusValue

__all__ = [
    "INPUT_COLUMNS",
    "FolioItemData",
    "evaluate",
    "is_access_note",
    "notes",
    "rules",
]


def evaluate(data: FolioItemData) -> AccessCondition:
    result = access_rules.evaluate(data)
    return AccessCondition(
        method=AccessMethod(type=cast(AccessMethodValue, result.method)),
        status=AccessStatus(type=cast(AccessStatusValue, result.status))
        if result.status
        else None,
        note=result.note,
    )
