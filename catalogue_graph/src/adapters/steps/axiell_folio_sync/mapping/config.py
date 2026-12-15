"""
AxC → FOLIO mapping configuration: the declarative "what maps to what".

This module holds only *data* — no logic that touches a MARC record or a FOLIO
tenant. The single source of truth is the :data:`FIELDS` table: each
:class:`FieldMap` row ties one field's inbound MARC source to its outbound FOLIO
resolution. The builders (see ``builders.py``) read from this — selection and
extraction both live there too.

RFC 090 references below point at the design spec:
https://github.com/wellcomecollection/docs/tree/main/rfcs/090-axiell-folio-sync
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

# Bumped whenever the mapping rules change; stamped into every payload's meta.
VERSION = "3.8.0"


# ── record selection (RFC 090 §Record selection) ─────────────────────────────
# A record is synced to FOLIO only if it is flagged for harvest AND is item-level.
# Both are read from the harvested MARCXML.
HARVEST_FLAG_SPEC = "980$a"  # present (non-empty) = opted in for FOLIO sync
RECORD_TYPE_ITEM = "ITEM"  # only item-level records are synced


# ── normalization tables & defaults ─────────────────────────────────────────────

# Axiell object_category (MARC 655$a) to FOLIO material type. Matching is
# case-insensitive but not whitespace-insensitive, so the key has to be the exact
# string AxC sends.
#
# Every key here is a value that actually occurs in the corpus, and every target
# exists in the FOLIO tenant, so nothing needs provisioning. The table covers
# every 655$a value present in the corpus; records carrying no 655$a at all fail,
# because there is no default (see MATERIAL_TYPE_FIELD). For the dated coverage
# figures see docs/axiell-folio-mapping-options.md, which carries the provenance.
MATERIAL_TYPE: dict[str, str] = {
    "Archives - Non-digital": "archive",
    "Archives - Digital": "archive",
    "Archives - Hybrid": "archive",
    "Moving Image - Non-digital": "film",
    "Moving Image - Digital": "video - digital",
    "Sound - Non-digital": "audio",
    "Sound - Digital": "audio - digital",
    # AxC says plain "Visual Material", never "Visual Material - Non-digital".
    # The old key was a near-miss, so the agreed non-projected graphic rule had
    # never once fired.
    "Visual Material": "non-projected graphic",
    "Pictures": "non-projected graphic",
}


# Map Axiell access categories (MARC 506$f) to FOLIO item statuses.
# Values are FOLIO's fixed item-status values and need no resolver.
# "Withdrawn" has not been seen in use on the prod tenant and should be
# confirmed against its FOLIO version before this is relied on.
ACCESS_ITEM_STATUS: dict[str, str] = {
    "OPEN": "Available",
    "OPENWITHADVISORY": "Available",
    # Available, not Restricted. Restricted material is genuinely available and
    # can be requested online. The restriction is that the reader signs to agree
    # to the conditions of viewing restricted material, and they do that before
    # the material is handed over, so it does not affect whether the item can be
    # requested or produced.
    "RESTRICTED": "Available",
    # Available, as Collection Information keeps migrated safeguarded and donor
    # permission items, so staff can still request them. The access statistical
    # code carries the restriction.
    "PERMISSIONREQUIRED": "Available",
    "SAFEGUARDED": "Available",
    # Unavailable, as agreed with Collection Information
    # (wellcomecollection/platform#6862).
    "CLOSED": "Unavailable",
    "MISSING": "Missing",
    "DEACCESSIONED": "Withdrawn",
    # The record's own data is known to be wrong, so the item's real state is
    # not known. "Unknown" says that, where "Unavailable" would assert something
    # about the item that nobody has established.
    "DATAISSUES": "Unknown",
}

# The access statistical code on the item, from the access category (506$f) and
# the use restriction (540$a) together: the agreed rows of the Access and
# Ordering status mapping (wellcomecollection/platform#6862). Keyed by access
# category, matched case-insensitively like ACCESS_ITEM_STATUS, then by use
# restriction, matched case-insensitively like USE_RESTRICTION_LOAN_TYPE. Values
# are FOLIO statistical codes, matched on their code, and each must exist in the
# tenant or the record fails.
#
# A pair not listed here, including either field being absent, gets no access
# code. Rows still under discussion (Open with Unavailable, Missing with
# Missing, Deaccessioned) are left out on purpose.
#
# The table holds the spreadsheet's rows and nothing inferred from them, with one
# exception: Restricted with Online request, which the spreadsheet's comment on
# its Restricted with Restricted row supplies, since AxC is replacing the use
# restriction "Restricted" with "Online request". Elsewhere "Restricted" appears
# only where the spreadsheet has a row for it, under Data issues and Missing.
# Open and Open with advisory have no such row, so an Open item whose 540$a is
# still Restricted gets no access code.
ACCESS_STATISTICAL_CODE: dict[str, dict[str, str]] = {
    "OPEN": {
        "Online request": "ONLINE REQUEST",
        "Manual request": "MANUAL REQUEST",
        "By appointment": "BY APPOINTMENT",
    },
    "OPENWITHADVISORY": {
        "Online request": "ONLINE REQUEST",
        "Manual request": "MANUAL REQUEST",
        "By appointment": "BY APPOINTMENT",
        "Unavailable": "UNAVAILABLE",
    },
    "RESTRICTED": {
        "Restricted": "RESTRICTED",
        "Online request": "RESTRICTED",
        "By appointment": "BY APPOINTMENT",
        "Unavailable": "UNAVAILABLE",
    },
    # The access category takes precedence for these three.
    "PERMISSIONREQUIRED": {
        "By approval": "DONOR PERMISSION",
        "By appointment": "DONOR PERMISSION",
    },
    "SAFEGUARDED": {
        "By approval": "SAFEGUARDED",
        "By appointment": "SAFEGUARDED",
    },
    "CLOSED": {
        "Unavailable": "CLOSED",
    },
    "DATAISSUES": {
        "Online request": "ONLINE REQUEST",
        "Manual request": "MANUAL REQUEST",
        "By appointment": "BY APPOINTMENT",
        "Unavailable": "UNAVAILABLE",
        "By approval": "DONOR PERMISSION",
        "Restricted": "ONLINE REQUEST",
    },
    "MISSING": {
        "Online request": "ONLINE REQUEST",
        "Manual request": "MANUAL REQUEST",
        "By appointment": "BY APPOINTMENT",
        "Unavailable": "UNAVAILABLE",
        "By approval": "DONOR PERMISSION",
        "Restricted": "ONLINE REQUEST",
    },
}

# Every code the table can produce. On update the upsert replaces any of these
# already on the item and keeps every other code, so a change in AxC moves the
# item from one access code to another without touching codes set in FOLIO.
ACCESS_STATISTICAL_CODES: frozenset[str] = frozenset(
    code for by_term in ACCESS_STATISTICAL_CODE.values() for code in by_term.values()
)

# AxC use restriction (MARC 540$a) to FOLIO loan type name. Keys are the terms
# AxC sends, matched case-insensitively. Only the two terms whose material can be
# requested circulate; every other term, an absent 540$a, and a term not listed
# here get DEFAULT_LOAN_TYPE. Unlike the material type, an unlisted term does not
# fail the record: the vocabulary has grown before, and "Unavailable" is the safe
# reading of a term nobody has mapped.
USE_RESTRICTION_LOAN_TYPE: dict[str, str] = {
    "Online request": "Can circulate",
    "Restricted": "Can circulate",
    "By appointment": "Unavailable",
    "Unavailable": "Unavailable",
    "By approval": "Unavailable",
    "Missing": "Unavailable",
    "Deaccessioned": "Unavailable",
    "Manual request": "Unavailable",
}

# Fallbacks when MARC data is missing.
# Material type has no default; records without 655$a fail rather than getting a
# misleading type. See MATERIAL_TYPE_FIELD.
# Loan type defaults to "Unavailable", for an absent or unlisted 540$a.

DEFAULT_LOAN_TYPE = "Unavailable"
# Item status defaults to "Unavailable"; unrecognised access categories raise
# instead of silently falling through.
DEFAULT_ITEM_STATUS = "Unavailable"
# The item statuses the sync itself sets. On update the item status follows AxC
# only while FOLIO holds one of these. Any other status (Checked out, Paged,
# Awaiting pickup, In transit and so on) belongs to circulation and is left
# alone, or the sync would undo a live loan or request.
SYNC_ITEM_STATUSES: frozenset[str] = frozenset(
    {*ACCESS_ITEM_STATUS.values(), DEFAULT_ITEM_STATUS}
)
DEFAULT_HOLDINGS_SOURCE = "MARC"
# Prefix for AxC's current location (852$b) in administrativeNotes. It identifies
# the note for replacement on updates. If changed after syncing begins, continue
# matching the old label to avoid orphaning or duplicating existing notes.
AXIELL_LOCATION_NOTE_PREFIX = "Axiell Current Location"
# FOLIO item note types for the typed location notes. Each must exist in the
# tenant (Settings, Inventory, Items, Item note types). The upsert identifies
# the sync's own notes by these types, so every existing note of either type is
# replaced on update, including one added by hand in FOLIO.
AXIELL_CURRENT_LOCATION_NOTE_TYPE = "Axiell Current Location"
AXIELL_NORMAL_LOCATION_NOTE_TYPE = "Axiell Normal Location"
# FOLIO item note type for the AxC hazards, one note per hazard. Like the
# location note types, it must exist in the tenant, and every existing note of
# this type is replaced on update, including one added by hand in FOLIO.
HAZARD_NOTE_TYPE = "Hazards note"
# The repeatable MARC field the XSLT writes each AxC hazard to: $b the hazard
# code (such as "HAZ-17") and $a its summary (such as "Poison").
HAZARD_TAG = "986"
# FOLIO instance identifier type used for the AxC object_number
# (the (AltRefNo)-prefixed 035$a).
LOCAL_IDENTIFIER_TYPE = "Local identifier"
# FOLIO instance status term, matched on its name or code, that marks an instance
# as written by this sync. It must exist in the tenant (Settings, Inventory,
# Instances, Instance status types), or every record fails to map. FOLIO allows
# one status per instance, so a status set by hand is replaced on update.
# Holdings and items carry no marker: they are found through their instance, and
# the sync finds all three by the ids derived from the AxC GUID.
SYNCED_INSTANCE_STATUS = "Synched by Axiell"

# AxC normal-location (MARC 984$b) codes that map to fixed FOLIO locations.
# FOLIO's location hierarchy is institution → campus → library → location, but the
# sync resolves a single *leaf* location UUID: RefCache indexes locations by code
# and name only, and a leaf implies its parents. Every rule below sits under the
# "Wellcome Collection" institution; each rule records its campus and library so
# the agreed hierarchy is reviewable here, but only ``location`` is ever looked up.


@dataclass(frozen=True)
class LocationRule:
    """One AxC normal-location → FOLIO location rule.

    Matching is on the *leading code* of the AxC location hierarchy — see
    :func:`_folio_location` for why that is the unit, rather than a prefix of the
    whole string. ``codes`` match that code exactly; ``prefixes`` match its start.
    Both are case-insensitive, like every other lookup in this module: AxC is not
    a controlled source of casing, and ``resolve_location`` folds case too, so a
    rule must not be the one thing that a re-cased value slips past.
    """

    location: str  # FOLIO leaf location name — the only part that is resolved
    # The agreed parent names. Reference only: a leaf location implies its
    # parents in FOLIO, so nothing here is sent or resolved.
    campus: str
    library: str
    codes: tuple[str, ...] = ()  # leading code, matched exactly (case-insensitive)
    prefixes: tuple[str, ...] = ()  # leading code, matched by prefix (case-insensitive)

    def matches(self, code: str) -> bool:
        """Whether ``code`` — a leading location code — selects this rule."""
        folded = code.casefold()
        if folded in {known.casefold() for known in self.codes}:
            return True
        return any(folded.startswith(prefix.casefold()) for prefix in self.prefixes)


# The FOLIO institution every rule below sits under. Reference only, like a
# rule's campus and library.
LOCATION_INSTITUTION = "Wellcome Collection"

# The agreed AxC → FOLIO location mapping. First match wins.
LOCATION_RULES: tuple[LocationRule, ...] = (
    LocationRule(
        codes=("215", "183"),
        location="AxC Euston Road",
        campus="Euston Road (Axiell)",
        library="Axiell sync",
    ),
    LocationRule(
        codes=("Deepstore",),
        location="AxC Deepstore",
        campus="Deepstore",
        library="Offsite (DS)",
    ),
    LocationRule(
        prefixes=("CLW",),
        location="AxC Constantine London West",
        campus="Constantine London West",
        library="Axiell sync",
    ),
)


def _leading_location_code(context: str | None) -> str:
    """The first code of an AxC location hierarchy path.

    AxC nests the hierarchy two ways at once: the path is "/"-separated and each
    segment is a ";"-separated code, so a real 984$b looks like
    ``"215/215;B11/215;B11;MR/…"`` and its leaf (984$c) like ``"215;B11;MR;84"``.
    Taking the first component of each split yields ``"215"`` from either spelling.
    """
    return (context or "").strip().split("/")[0].split(";")[0].strip()


def _folio_location(location: str | None) -> str | None:
    """Resolve an AxC location to the matching FOLIO leaf location.

    Match on the leading code (before "/" or ";") so hierarchy units like
    ``"215"`` do not swallow values like ``"2150"`` or ``"215A"``. If no rule
    matches, fall back to that leading code for tenant lookup; unresolved
    locations are reported instead of being silently shelved.
    """
    code = _leading_location_code(location)
    if not code:
        return location
    for rule in LOCATION_RULES:
        if rule.matches(code):
            return rule.location
    return code


# The FOLIO record ids come from the AxC GUID (MARC 001), which is itself a UUID.
# The instance takes the GUID as its id, and the holdings and item take a UUIDv5
# derived in the GUID as namespace, so each id is a pure function of the GUID.
# That is how the sync and the deletion cascade find a record again with nothing
# stored. The entity names below must never change: a different name gives every
# holdings or item a new id, so the sync would no longer find any record it has
# written and would create duplicates. FOLIO generates the hrid; the sync sends
# none.
HOLDINGS_ID_NAME = "holdings"
ITEM_ID_NAME = "item"


def _guid(source_id: str) -> uuid.UUID:
    """The AxC GUID as a UUID.

    Parsing ignores case and surrounding whitespace, so a change of either in 001
    cannot move a record to a new id. Raises ``ValueError`` if 001 is not a UUID;
    ``_extract_record`` rejects such a record before any id is derived.
    """
    return uuid.UUID(source_id.strip())


def _instance_id(source_id: str) -> str:
    return str(_guid(source_id))


def _holdings_id(source_id: str) -> str:
    return str(uuid.uuid5(_guid(source_id), HOLDINGS_ID_NAME))


def _item_id(source_id: str) -> str:
    return str(uuid.uuid5(_guid(source_id), ITEM_ID_NAME))


# ── the AxC ⇄ FOLIO field map (single source of truth) ──────────────────────────
#
# One :class:`FieldMap` row ties both sides of a single field together:
#
#   • inbound  — the MARC ``spec`` whose value populates ``CanonicalRecord.<canonical>``
#   • outbound — how that value is turned into a FOLIO UUID (resolver / default /
#                normalization ``table``)
#
# Resolved fields (value → FOLIO tenant UUID) are named constants so the builders
# reference the exact same row they are extracted from; plain passthrough fields
# (title and so on) that need no tenant lookup appear inline in ``FIELDS``.


@dataclass(frozen=True)
class FieldMap:
    """One AxC → FOLIO field mapping — the inbound MARC source and the outbound
    FOLIO resolution declared together.

    ``marc`` is ``None`` for a FOLIO field with no AxC source (resolved from a
    constant, e.g. the holdings source). ``resolver`` is ``None`` for a plain
    passthrough field (title) that needs no FOLIO tenant lookup.
    ``required`` and ``default`` are mutually exclusive: a field either has
    something to fall back on or it fails when the record carries no value.

    ``strict_table`` makes ``table`` the permitted vocabulary: unmapped values
    fail instead of being passed to the resolver. Use it when the table encodes
    a decision, not just a spelling, to prevent unintended FOLIO matches.

    ``unmapped_to_default`` also keeps unmapped values away from the resolver,
    but gives them ``default`` instead of failing. Use it when the table is a
    decision and the default is a safe answer for a value nobody has mapped.
    The two are mutually exclusive.
    """

    canonical: str | None  # CanonicalRecord attribute name (None = no AxC source)
    marc: str | None = None  # MARC source spec: "TAG$sub" (datafield) / "TAG" (control)
    resolver: str | None = None  # RefCache method name: AxC value → FOLIO UUID
    default: str | None = None  # fallback when the record carries no value
    label: str | None = None  # human label used in MappingError messages
    table: dict[str, str] | None = None  # AxC-code → FOLIO-name normalization
    location: bool = False  # apply LOCATION_RULES before resolving
    required: bool = False  # no value → MappingError, instead of a default
    strict_table: bool = False  # value absent from `table` → MappingError
    unmapped_to_default: bool = False  # value absent from `table` → `default`


# Resolved fields → FOLIO tenant UUIDs. Referenced by both FIELDS (extraction)
# and the builders (resolution), so source and target never drift apart.
MATERIAL_TYPE_FIELD = FieldMap(
    "object_category",
    marc="655$a",
    resolver="resolve_material_type",
    label="material type",
    # Required, with no default: a record carrying no 655$a fails rather than
    # being given a plausible-looking wrong type.
    required=True,
    strict_table=True,
    # Fold keys to lowercase so the case-insensitive lookup in `_resolve` (which
    # lowercases the incoming AxC value) matches whatever case AxC sends.
    table={key.lower(): value for key, value in MATERIAL_TYPE.items()},
)
# The AxC *current* location. Extraction only: it feeds the administrative note
# and the Axiell Current Location item note verbatim, and is not resolved to a
# FOLIO location UUID, because the shelf location comes from
# NORMAL_LOCATION_FIELD below. Hence no resolver and no default.
CURRENT_LOCATION_FIELD = FieldMap(
    "current_location",
    marc="852$b",
)
# AxC normal location maps to FOLIO permanentLocation. The XSLT writes it to
# local field 984 ($b), which avoids 983 because that field already carries part
# references; 984 is otherwise unused in this harvest.
#
# `required=True` means missing or unknown normal locations fail the record
# instead of silently creating a plausible but wrong default location.
NORMAL_LOCATION_FIELD = FieldMap(
    "normal_location",
    marc="984$b",
    resolver="resolve_location",
    label="normal location",
    location=True,
    required=True,
)
# item.permanentLoanType comes from the AxC use restriction (540$a), through
# USE_RESTRICTION_LOAN_TYPE. An absent or unlisted term gets DEFAULT_LOAN_TYPE
# rather than reaching the resolver, where a raw AxC term such as "Unavailable"
# could match a tenant loan type by accident.
LOAN_TYPE_FIELD = FieldMap(
    "use_restriction",
    marc="540$a",
    resolver="resolve_loan_type",
    default=DEFAULT_LOAN_TYPE,
    label="loan type",
    table={key.lower(): value for key, value in USE_RESTRICTION_LOAN_TYPE.items()},
    unmapped_to_default=True,
)
# The note types of the two typed location notes on the item. Resolved from a
# constant, like the loan type. A note type the tenant does not know fails the
# record: an untyped note could not be told apart from a cataloguer's on the next
# update, so writing one would leave a duplicate behind every run.
CURRENT_LOCATION_NOTE_TYPE_FIELD = FieldMap(
    None,
    resolver="resolve_item_note_type",
    default=AXIELL_CURRENT_LOCATION_NOTE_TYPE,
    label="item note type",
)
NORMAL_LOCATION_NOTE_TYPE_FIELD = FieldMap(
    None,
    resolver="resolve_item_note_type",
    default=AXIELL_NORMAL_LOCATION_NOTE_TYPE,
    label="item note type",
)
# The note type of the hazard notes. A FieldMap cannot read a repeatable field,
# so builders._hazard_notes reads 986 itself; this row only resolves the type.
# The record fails when it has a hazard and the tenant lacks the type, for the
# same reason as the location note types.
HAZARD_NOTE_TYPE_FIELD = FieldMap(
    None,
    marc=HAZARD_TAG,
    resolver="resolve_item_note_type",
    default=HAZARD_NOTE_TYPE,
    label="hazard note type",
)
# The item note types the sync owns. On update the upsert removes every note of
# these types before adding the payload's, so a hazard removed in AxC is removed
# from FOLIO too, rather than kept because the payload no longer carries its type.
SYNC_ITEM_NOTE_TYPES: tuple[str, ...] = (
    AXIELL_CURRENT_LOCATION_NOTE_TYPE,
    AXIELL_NORMAL_LOCATION_NOTE_TYPE,
    HAZARD_NOTE_TYPE,
)
# holdings.sourceId is resolved from a constant, not from any AxC field.
HOLDINGS_SOURCE_FIELD = FieldMap(
    None,
    resolver="resolve_holdings_source",
    default=DEFAULT_HOLDINGS_SOURCE,
    label="holdings source",
)
# instance.identifiers[].identifierTypeId is a constant ("Local identifier"); the
# identifier *value* passes through from object_number (the (AltRefNo)-prefixed
# 035$a) in build_instance.
LOCAL_IDENTIFIER_FIELD = FieldMap(
    None,
    resolver="resolve_identifier_type",
    default=LOCAL_IDENTIFIER_TYPE,
    label="identifier type",
)
# instance.statusId, the synced marker, is a constant too: every instance gets
# the same term.
SYNCED_INSTANCE_STATUS_FIELD = FieldMap(
    None,
    resolver="resolve_instance_status",
    default=SYNCED_INSTANCE_STATUS,
    label="instance status",
)
# The item's access statistical code. It reads two AxC fields, which a FieldMap
# cannot express, so builders._access_statistical_code picks the code from
# ACCESS_STATISTICAL_CODE and passes it here as the default to resolve.
ACCESS_STATISTICAL_CODE_FIELD = FieldMap(
    None,
    resolver="resolve_statistical_code",
    label="access statistical code",
)

# The full AxC-source table. Resolved rows are the named constants above; the
# plain rows below are extracted straight onto the CanonicalRecord.
FIELDS: tuple[FieldMap, ...] = (
    FieldMap("source_id", marc="001"),  # Axiell GUID — identifies the record
    FieldMap("title", marc="245$a"),  # → instance.title
    FieldMap(
        "object_number", marc="035$a(AltRefNo)"
    ),  # (AltRefNo)-prefixed 035$a → instance.identifiers (local identifier)
    MATERIAL_TYPE_FIELD,  # → item.materialType
    CURRENT_LOCATION_FIELD,  # → Axiell Current Location admin and item notes
    NORMAL_LOCATION_FIELD,  # → permanent locations + Axiell Normal Location note
    # → item.status, via ACCESS_ITEM_STATUS, and with 540$a the item's access
    # statistical code, via ACCESS_STATISTICAL_CODE
    FieldMap("access_category", marc="506$f"),
    # → item.permanentLoanType, via USE_RESTRICTION_LOAN_TYPE, and with 506$f
    # the item's access statistical code
    LOAN_TYPE_FIELD,
    # → item.barcode. Absent means the payload omits it, so a barcode set in
    # FOLIO is kept. FOLIO rejects a duplicate, which fails the record.
    FieldMap("barcode", marc="876$p"),
    # The hazards (repeatable 986) are not listed: a row here extracts one
    # value, so builders._extract_record reads them. See HAZARD_NOTE_TYPE_FIELD.
)

# Inbound extraction map derived from FIELDS: CanonicalRecord attr → MARC spec.
# Spec syntax: "TAG$subfield" for datafields, "TAG" for controlfields.
MARC_SOURCE: dict[str, str] = {
    f.canonical: f.marc for f in FIELDS if f.canonical and f.marc
}
