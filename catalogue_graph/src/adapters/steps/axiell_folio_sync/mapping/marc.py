"""
MARCXML reading primitives + the CanonicalRecord intermediate model.

This module knows *how* to pull values out of MARCXML (namespace handling,
control vs. data fields) but deliberately not *which* MARC field feeds which
record field — that single source of truth lives in ``mapping.MARC_SOURCE``.
``builders._extract_record()`` drives the ``extract()`` primitive below from that
table to populate a :class:`CanonicalRecord`.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from pymarc.record import Record

from adapters.transformers.marc.common import (
    first_non_empty_subfield,
    non_empty_subfields,
)
from utils.marc import parse_single_marc_record


class MappingError(ValueError):
    """Raised when a required MARC field is absent or a lookup cannot be resolved.

    ``reason`` states the cause without the record's own values, so failures
    with the same cause can be grouped in a failure summary. It defaults to the
    message.
    """

    def __init__(self, message: str, *, reason: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason or message


@dataclass
class CanonicalRecord:
    """Intermediate model extracted from a single MARCXML record."""

    source_id: str
    title: str | None = None  # 245$a
    object_number: str | None = None  # (AltRefNo) 035$a, prefix stripped — AxC local id
    object_category: str | None = None  # 655$a — feeds material type
    current_location: str | None = None  # 852$b — AxC current location
    # 984$b — AxC normal (home) location. Where the item lives, as opposed to
    # current_location, which is where it is right now: a loan or reading-room
    # request moves the latter and leaves this alone. This is the sole source of
    # the FOLIO location on both the holdings and the item, and it is required
    # with no default. See config.NORMAL_LOCATION_FIELD.
    normal_location: str | None = None
    # 506$f — the standardized access term (OPEN, CLOSED, RESTRICTED, …).
    # Feeds the item's status; see config.ACCESS_ITEM_STATUS. It does not feed the
    # loan type, which comes from use_restriction.
    access_category: str | None = None
    # 540$a: the use restriction, which says how the item can be requested
    # (Online request, By appointment, ...). Feeds the item's permanent loan
    # type; see config.USE_RESTRICTION_LOAN_TYPE.
    use_restriction: str | None = None
    # 876$p: the record's own barcode, not a location barcode. Feeds item.barcode.
    barcode: str | None = None
    # 986: the hazards, one "code: summary" string each, in AxC's order. Feeds
    # the hazard item notes; see extract_hazards.
    hazards: list[str] = field(default_factory=list)
    deleted: bool = False


# ── extraction primitives ─────────────────────────────────────────────────────


def parse_xml(xml_content: str) -> Record:
    """Parse a MARCXML string into a pymarc Record."""
    return parse_single_marc_record(xml_content)


def extract(record: Record, spec: str) -> str | None:
    """Extract one value using ``"TAG$subfield"`` (datafield) or ``"TAG"`` (controlfield).

    A datafield spec may carry an optional MARC-035-style ``"(Prefix)"`` namespace
    qualifier — e.g. ``"035$a(AltRefNo)"`` — to pick the subfield whose value carries
    that ``(Prefix)value`` namespace and return the bare ``value`` with the prefix
    stripped. This is needed because a record can hold several ``035$a`` subfields,
    one per identifier scheme (``(Calm RefNo)``, ``(AltRefNo)``, ``(accession number)``,
    Sierra bib numbers, …); the first non-empty one is whatever order Adlib serialised.
    Prefix parsing mirrors ``transformers.marc.other_identifiers.format_field``.

    This is the only field-access primitive callers need; the table of which
    spec feeds which record field lives in ``mapping.MARC_SOURCE``.
    """
    if "$" in spec:
        tag, code = spec.split("$", 1)
        code, _, prefix = code.partition("(")
        if prefix:
            # Restore the leading "(" the partition stripped: "(AltRefNo)".
            wanted = f"({prefix}"
            for subfield in non_empty_subfields(tag.strip(), code.strip(), record):
                if subfield.startswith(wanted):
                    return subfield[len(wanted) :].strip() or None
            return None
        return first_non_empty_subfield(tag.strip(), code.strip(), record)
    # Control field (e.g. 001, 003, 005, 008)
    tag = spec.strip()
    fields = record.get_fields(tag)
    if not fields:
        return None
    value: str = getattr(fields[0], "data", "") or ""
    return value.strip() or None


def extract_hazards(record: Record, tag: str) -> list[str]:
    """One "code: summary" string per hazard field, in record order.

    The XSLT writes each AxC hazard to its own field, with the code in $b and
    the summary in $a, and leaves either out when it is empty. A hazard with
    only one of them gives that one alone; a field with neither is skipped.
    """
    hazards = []
    for hazard_field in record.get_fields(tag):
        parts = [(hazard_field.get(code) or "").strip() for code in ("b", "a")]
        text = ": ".join(part for part in parts if part)
        if text:
            hazards.append(text)
    return hazards
