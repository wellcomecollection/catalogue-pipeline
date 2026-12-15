# Axiell to FOLIO field mappings

This describes what the Axiell Collections (AxC) to FOLIO sync writes to FOLIO,
and where each value comes from. For every AxC item-level record, the sync
creates or updates a linked set of three records in FOLIO: an Instance, a
Holdings record, and an Item. It does this through the FOLIO Inventory API.

## Where this lives in the code

| Concern | File |
| --- | --- |
| Mapping table and constants | `src/adapters/steps/axiell_folio_sync/mapping/config.py` |
| Builders (the logic) | `src/adapters/steps/axiell_folio_sync/mapping/builders.py` |
| MARC extraction primitive | `src/adapters/steps/axiell_folio_sync/mapping/marc.py` |
| Payload contracts | `src/adapters/steps/axiell_folio_sync/mapping/payloads.py` |

Mapping version: **3.7.0** (`config.VERSION`), stamped into every payload's
`meta` block so you can tell which rules produced a given record.

## What gets synced

Two gates, and a record has to pass both:

| Gate | MARC | Rule |
| --- | --- | --- |
| Harvest flag | `980 $a` | Present and non-empty. This is the curator-facing opt-in to the FOLIO sync. |
| Record level | `351 $c` | Equals `ITEM`, case-insensitive. |

A record that is not item-level is skipped: not created, not updated, not
suppressed, and not counted as an error. That includes one that synced as an
item and has since changed level.

**Unticking Harvest suppresses; ticking it again restores**, as agreed with
Collection Information (wellcomecollection/platform#6663). An item-level record
without `980 $a` has its FOLIO records suppressed with `suppress_by_guid`:
`discoverySuppress` on the item, holdings and instance, and `staffSuppress` on
the instance. It is suppressed whatever `HARD_DELETE` says, so it can come back.
The sync cannot tell an unticked record from one never ticked without looking,
so each costs three lookups. One with nothing in FOLIO is a no-op, counted in
`unflagged_never_synced` and `skipped`; `unflagged` counts them all. The
entities suppressed this way are counted in `unflagged_suppressed`, as well as
in `suppressed`.

An entity whose flags are already set is not written again, so editing a record
in Collections after it was unticked does not count as a fresh suppression. When
all three are already suppressed the record is counted in
`unflagged_already_suppressed` and `skipped`, and gets no manifest entry. A
record unsuppressed by hand in FOLIO while it is still unticked is suppressed
again on its next edit, because its flags are no longer set.

A selected record carries `discoverySuppress: false` on all three payloads and
`staffSuppress: false` on the instance, so ticking Harvest again updates the
same three records, found by the ids derived from the GUID, and clears the
suppression. FOLIO does not record who suppressed a record, so this also clears
a suppression set by hand in FOLIO on the next update of a selected record.

A record unticked and then hard deleted in Collections is hard deleted from
FOLIO as usual (see [Deletion](#deletion)). Ticked again after that, it would
be created afresh under the same ids.

The gates live in `builders._selection`, which `is_selected_for_sync`,
`select_and_build` and `unflagged_guid` share so they cannot disagree.

## Deletion

A record hard deleted in Collections has its FOLIO item, holdings and instance
hard deleted, in that order, as agreed with Collection Information
(wellcomecollection/platform#6833). The deletion reaches the sync in one of two
ways, and both end in `delete_by_guid` in the second pass of a run:

| Signal | When | GUID deleted |
| --- | --- | --- |
| Superseded GUID | The collectId is reused for a new record. The reconcile step writes a deletion fact for the old GUID. | The GUID in the fact |
| Tombstone | The collectId is not reused. The record arrives as an OAI-PMH tombstone (`deleted=true`) with its content preserved. | The `001` of the preserved content |

A tombstone is acted on only when no other record holds its GUID in the
reconciler store, since deleting it would remove that record's FOLIO records.
A tombstone with no content, or for a record never synced, does nothing.

The delete is child first, stops before the parent if a child delete fails, and
treats a record already gone as done. `HARD_DELETE` (set to `true` in Terraform)
or the event's `hard_delete` field chooses it; with it off, the same records are
suppressed instead. A record restored in Collections after its FOLIO records
were deleted is created again under the same ids, with new HRIDs and none of
its FOLIO history.

## How MARC fields are read

Each field's inbound source is written as a short spec string in `config.FIELDS`,
which `marc.extract()` reads. There are three forms:

| Spec | Meaning |
| --- | --- |
| `TAG` | A control field, such as `001`. |
| `TAG$sub` | The first non-empty subfield, such as `245$a`. |
| `TAG$sub(Prefix)` | The subfield whose value uses the given `(Prefix)value` namespace, returned with the prefix removed. |

The last form matters for `035 $a`. The XSLT prefixes every `035 $a` it emits
with its identifier scheme, for example `(AltRefNo)value`, `(accession number)value`,
or `(Bibliographic Number)value` for a Sierra bib number. Adlib serialises these
in no particular order, so a plain "first non-empty" read could pick up the wrong
one. The spec `035$a(AltRefNo)` picks out the object_number specifically and
strips the `(AltRefNo)` prefix, using the same prefix parsing as
`transformers.marc.other_identifiers.format_field`. A record with no `(AltRefNo)`
035 gets no Local identifier at all, rather than being given the wrong one.

## Record ids

Each of the three records gets a FOLIO `id` from the AxC GUID (MARC `001`),
which is itself a UUID (`config.py`). The sync sends the id on create and looks
the record up by it on every later run, and deletion facts, which carry only the
GUID, derive the same ids. The GUID is parsed as a UUID, so case and surrounding
whitespace do not matter, and a `001` that is not a UUID fails the record.

| Record | `id` |
| --- | --- |
| Instance | the GUID itself |
| Holdings | `uuid5(<001>, "holdings")` |
| Item | `uuid5(<001>, "item")` |

The sync sends no `hrid`; FOLIO generates it. The names `holdings` and `item`
must never change: a different name gives every holdings or item a new id, and
the sync would create duplicates of everything it has written.

## Instance

Built by `build_instance` in `builders.py`, against the `payloads.Instance`
contract. The `source` is `FOLIO` because the instance is created natively in
FOLIO, with no linked SRS MARC record.

| FOLIO field | Value | Source | Notes |
| --- | --- | --- | --- |
| `id` | Instance id, see [Record ids](#record-ids) | MARC `001` (GUID) | Required. |
| `title` | Title text | MARC `245 $a` | Required. A mapping error is raised if it is missing. |
| `source` | `FOLIO` | Constant | |
| `instanceTypeId` | FOLIO instance-type UUID | Constant, via `RefCache.instance_type_id()` | |
| `identifiers[].identifierTypeId` | `Local identifier` UUID | Constant, via `resolve_identifier_type` | The whole `identifiers` list is left out when there is no object_number, and the instance's identifiers are then left as they are. On update the existing `Local identifier` is replaced and identifiers of other types are kept. |
| `identifiers[].value` | The object_number, with its prefix removed | MARC `035 $a(AltRefNo)` | For example `(AltRefNo)SA/BSI` becomes `SA/BSI`. |
| `statusId` | `Synched by Axiell` instance status UUID | Constant, via `resolve_instance_status` | Marks the instance as synced. Matched on the status term's name or code, and must exist in the tenant (Settings, Inventory, Instances, Instance status types); an unknown term fails the record. On update it overwrites any other status, because FOLIO allows only one. |

## Holdings

Built by `build_holdings` in `builders.py`, against the `payloads.Holdings`
contract.

| FOLIO field | Value | Source | Notes |
| --- | --- | --- | --- |
| `id` | Holdings id, see [Record ids](#record-ids) | MARC `001` | Required. |
| `instanceId` | Parent instance id | MARC `001` | Derived the same way as the instance's own id. |
| `sourceId` | Holdings-source UUID | Constant, via `resolve_holdings_source` (default `MARC`) | |
| `permanentLocationId` | FOLIO location UUID | MARC `984 $b` (AxC **normal** location), via `resolve_location` | The location rules below apply. No default: a missing `984 $b`, or a location the tenant does not know, fails the record with a `MappingError`. |

## Item

Built by `build_item` in `builders.py`, against the `payloads.Item` contract.

| FOLIO field | Value | Source | Notes |
| --- | --- | --- | --- |
| `id` | Item id, see [Record ids](#record-ids) | MARC `001` | Required. |
| `holdingsRecordId` | Parent holdings id | MARC `001` | Derived the same way as the holdings' own id. |
| `status.name` | Item-status name | MARC `506 $f` (access category), via `ACCESS_ITEM_STATUS` (default `Unavailable`) | Table value is final; statuses are a fixed FOLIO enum, not tenant reference data. On update the status follows AxC only while FOLIO holds a status the sync itself sets (`SYNC_ITEM_STATUSES`); a circulation status such as `Checked out` is sent back unchanged. See `_payload_for_update` in `upsert/entities.py`. |
| `materialType.id` | Material-type UUID | MARC `655 $a`, via `resolve_material_type` | Uses the normalization table below. No default: an absent or unmapped category fails the record. |
| `permanentLoanType.id` | Loan-type UUID | MARC `540 $a` (use restriction), via `USE_RESTRICTION_LOAN_TYPE` and `resolve_loan_type` (default `Unavailable`) | See the loan type table below. An absent or unlisted term takes the default rather than failing the record. |
| `permanentLocation.id` | FOLIO location UUID | MARC `984 $b` (AxC **normal** location), via `resolve_location` | Same source and rules as the holdings location above, so the two always agree. |
| `barcode` | The record's own barcode | MARC `876 $p` | Not a location barcode. When absent it is left out of the payload, so a barcode set in FOLIO is kept. FOLIO requires barcodes to be unique across the tenant, so a duplicate is refused and fails the record. |
| `notes[]` | `Axiell Current Location` note: `<852 $b>` | MARC `852 $b`, or `unknown` when absent | A typed item note, `staffOnly: false`, so the FOLIO enrichment endpoint can read it. The note type is resolved via `resolve_item_note_type` and must exist in the tenant; an unknown type fails the record. Always written. On update the upsert replaces every existing note of this type and keeps notes of other types. |
| `notes[]` | `Axiell Normal Location` note: `<984 $b>` | MARC `984 $b` | Same rules as the current location note. The raw AxC value, not the resolved FOLIO location. Never absent, because `984 $b` is required. |
| `notes[]` | `Hazards note`: `<986 $b>: <986 $a>`, for example `HAZ-17: Poison` | MARC `986`, repeatable | One note per hazard, in AxC order, `staffOnly: true`. A hazard with only a code or only a summary gives that one alone. The note type must exist in the tenant when the record has a hazard. On update every existing note of this type is replaced, and removed when AxC has no hazards, since the upsert treats all three note types as the sync's (`SYNC_ITEM_NOTE_TYPES`) whether or not the payload carries them. |
| `administrativeNotes[]` | `"Axiell Current Location: <852 $b>"` | MARC `852 $b`, or `unknown` when absent | Keeps the raw AxC current location as an administrative note as well as the typed note. The label is in the string because an administrative note carries no type, and is also what the upsert matches on to reclaim the note. Always written, so an update cannot leave a stale location behind. |
| `statisticalCodeIds[]` | Access statistical code UUID | MARC `506 $f` and `540 $a` together, via `ACCESS_STATISTICAL_CODE` and `resolve_statistical_code` | See the access statistical code table below. A pair outside the table gets no access code. The code must exist in the tenant; an unknown code fails the record. On update any access code already on the item is replaced and every other code is kept. |

## How values are resolved to FOLIO UUIDs

For any field that needs a FOLIO tenant UUID, `_resolve` in `builders.py` runs
the raw AxC value through these steps in order:

1. Start with the raw AxC value.
2. If the field is **required** and that value is empty, raise a `MappingError`
   immediately, because there is no default to fall back on. The normal location
   and the material type are the required fields today.
3. Apply the location rules (location fields only), which resolve the AxC hierarchy
   to a FOLIO location name.
4. Apply the normalization table (if the field has one). If the field also sets
   `strict_table` and the value is not in the table, raise a `MappingError` here,
   before the resolver is consulted. The material type is the only strict field
   today.
5. Fall back to the field's default if the value is now empty. A required field has
   no default, so this step never applies to one.
6. Look the resulting name up through the matching `RefCache` resolver to get a UUID.

If the resolved name is unknown to the FOLIO tenant, the sync raises a
`MappingError` instead of sending a payload that FOLIO would reject with a 422.
Either way the record is reported as an error rather than written. Nothing is
silently substituted.

### Material type

AxC `object_category` (`655 $a`) maps to a FOLIO material-type name. Matching is
case-insensitive. CSV: [`material-type.csv`](axiell-folio-mappings/material-type.csv).

| AxC object_category (`655 $a`) | FOLIO material type |
| --- | --- |
| `Archives - Non-digital` | `archive` |
| `Archives - Digital` | `archive` |
| `Archives - Hybrid` | `archive` |
| `Moving Image - Non-digital` | `film` |
| `Moving Image - Digital` | `video - digital` |
| `Sound - Non-digital` | `audio` |
| `Sound - Digital` | `audio - digital` |
| `Visual Material` | `non-projected graphic` |
| `Pictures` | `non-projected graphic` |
| Anything else | `MappingError`: the table is the agreed vocabulary, so a value outside it is rejected before the tenant is consulted |
| *(absent)* | `MappingError`: required, with no default |

The digital rows take the `non-requestable` halves because this tenant encodes
requestability in the material type, and a digital surrogate is not the carrier a
reader requests.

That same fact is why the table is strict (`strict_table` on
`MATERIAL_TYPE_FIELD`). Being required only rejects an absent `655 $a`; on its
own it would not stop an unmapped value, because `_resolve` hands an unmapped
value to the resolver unchanged and `resolve_material_type` accepts any name the
tenant carries. A new AxC value of `archive`, `computer media` or even `book`
would then sync with a requestability nobody agreed. For the AxC value
distribution behind this table, see
[axiell-folio-mapping-options.md](axiell-folio-mapping-options.md) section 3.

### Access category to item status

`access_category` (`506 $f`) maps to a FOLIO item status. Case-insensitive.
Values are FOLIO's fixed enum, so nothing is resolved against the tenant. CSV:
[`item-status.csv`](axiell-folio-mappings/item-status.csv).

| AxC access category (`506 $f`) | FOLIO item status |
| --- | --- |
| `OPEN`, `OPENWITHADVISORY` | `Available` |
| `RESTRICTED` | `Available` (see below) |
| `PERMISSIONREQUIRED`, `SAFEGUARDED` | `Available` (see below) |
| `CLOSED` | `Unavailable` |
| `MISSING` | `Missing` |
| `DEACCESSIONED` | `Withdrawn` |
| `DATAISSUES` | `Unknown` |
| *(absent)* | `Unavailable` (`DEFAULT_ITEM_STATUS`) |
| *(present but unrecognised)* | `MappingError` |

**`RESTRICTED` is `Available`, not `Restricted`.** Restricted material is
genuinely available and can be requested online. The restriction is that the
reader signs to agree to the conditions of viewing restricted material, and they
do that before the material is handed over, so it does not affect whether the
item can be requested or produced.

**On update the status follows AxC, within limits.** The sync replaces the
status only while FOLIO holds one the sync itself sets: `Available`,
`Unavailable`, `Unknown`, `Missing` or `Withdrawn` (`SYNC_ITEM_STATUSES`,
derived from the table). Once circulation has moved the item to any other
status, such as `Checked out`, `Paged`, `Awaiting pickup`, `In transit` or
`Long missing`, FOLIO's status is sent back unchanged, so an
update cannot undo a live loan or request. A status set by hand in FOLIO to one
of the sync's own values, such as `Missing`, is overwritten on the next update.

`Withdrawn` is unconfirmed on this tenant's FOLIO version. The status is one
of two gates on a request, the other being the request policy selected by the
circulation rules: in mod-circulation's `RequestTypeItemStatusWhiteList`,
`Unavailable`, `Unknown` and `Withdrawn` permit no request type, and `Missing`
permits only holds.

### Loan type: from the use restriction

The loan type comes from `540 $a`, the use restriction, which says how the item
can be requested. Matching is case-insensitive. CSV:
[`loan-type.csv`](axiell-folio-mappings/loan-type.csv).

| `540 $a` (use restriction) | Loan type |
| --- | --- |
| `Online request`, `Restricted` | `Can circulate` |
| `By appointment`, `Unavailable`, `By approval`, `Missing`, `Deaccessioned`, `Manual request` | `Unavailable` |
| absent, or a term not in the table | `Unavailable` |

An unlisted term does not fail the record and is never passed to the tenant as a
loan type name (`unmapped_to_default` on the `FieldMap`). The access category
(`506 $f`) does not reach the loan type; it drives the item status and, with
`540 $a`, the access statistical code.

Requests must pass both the item-status whitelist and the request policy.
mod-circulation selects that policy from circulation rules, which include
`loanTypeId`. Loan type also affects loan period and renewability through the
loan policy. This tenant's rules and policies have not been examined, so its
effect here is unknown. See the options document, section 2.

### Access statistical code: from the access category and the use restriction

The item carries at most one access statistical code, chosen by `506 $f` and
`540 $a` together (`ACCESS_STATISTICAL_CODE`). CSV:
[`statistical-code.csv`](axiell-folio-mappings/statistical-code.csv). These are
the agreed rows of the Access and Ordering status mapping
(wellcomecollection/platform#6862). Both fields match case-insensitively. The
instance and holdings carry no statistical code from the sync.

| `506 $f` (access category) | `540 $a` (use restriction) | Statistical code |
| --- | --- | --- |
| `OPEN` | `Online request`, `Manual request`, `By appointment` | `ONLINE REQUEST`, `MANUAL REQUEST`, `BY APPOINTMENT` |
| `OPENWITHADVISORY` | as `OPEN`, plus `Unavailable` | as `OPEN`, plus `UNAVAILABLE` |
| `RESTRICTED` | `Restricted` or `Online request` | `RESTRICTED` |
| `RESTRICTED` | `By appointment`, `Unavailable` | `BY APPOINTMENT`, `UNAVAILABLE` |
| `PERMISSIONREQUIRED` | `By approval`, `By appointment` | `DONOR PERMISSION` |
| `SAFEGUARDED` | `By approval`, `By appointment` | `SAFEGUARDED` |
| `CLOSED` | `Unavailable` | `CLOSED` |
| `DATAISSUES`, `MISSING` | `Online request`, `Manual request`, `By appointment`, `Unavailable` | `ONLINE REQUEST`, `MANUAL REQUEST`, `BY APPOINTMENT`, `UNAVAILABLE` |
| `DATAISSUES`, `MISSING` | `By approval` | `DONOR PERMISSION` |
| `DATAISSUES`, `MISSING` | `Restricted` | `ONLINE REQUEST` |
| any other pair, or either field absent | | none |

A pair outside the table gets no access code and the record still syncs. That
includes the rows still under discussion: `OPEN` with `Unavailable`, `MISSING`
with `Missing`, and `DEACCESSIONED`. The table lists the spreadsheet's rows and
infers none, except `RESTRICTED` with `Online request`, which the spreadsheet's
comment supplies because AxC is replacing the use restriction `Restricted` with
`Online request`. `OPEN` and `OPENWITHADVISORY` have no `Restricted` row, so an
open item whose `540 $a` is still `Restricted` gets no access code.

Each code is matched on its FOLIO code and must exist in the tenant; a code the
tenant lacks fails the record. On update the upsert removes any access code
already on the item, using the ids of every code in the table that the tenant
holds (`PayloadMeta.access_statistical_code_ids`), and adds the new one. Codes added in FOLIO
are kept, so an access change in AxC moves the item from one code to another.

### The synced marker

The instance carries the `Synched by Axiell` instance status (`SYNCED_INSTANCE_STATUS`),
which is how staff and searches tell a synced instance apart. Holdings and items
carry no marker of their own: they are reached through their instance, and the
sync finds all three by the ids derived from the AxC GUID, not by the marker.

### Location rules

CSV: [`locations.csv`](axiell-folio-mappings/locations.csv).

The AxC normal location (`984 $b`) maps to a FOLIO location by the **leading code**
of its hierarchy. AxC nests two ways at once: the path is `/`-separated and each
segment is `;`-separated, so `984 $b` reads `215/215;B11/215;B11;MR/...` and its leaf
(`984 $c`) reads `215;B11;MR;84`. Taking the first component of each split gives
`215` from either spelling, which is the unit these rules match. Comparing whole
codes rather than string prefixes also means `215` cannot swallow `2150` or `215A`.
Code and prefix matching is case-insensitive, as every other lookup in the mapping
is: AxC does not control its own casing, and `resolve_location` folds case too.

First match wins. FOLIO's hierarchy is institution, campus, library, location,
but only the leaf is resolved (`RefCache` indexes by code and name, and a leaf
implies its parents); the parents are listed because they are what was agreed and
what provisioning the tenant requires. The institution is `Wellcome Collection`
throughout.

| Leading code | Campus | Library | FOLIO location (resolved) |
| --- | --- | --- | --- |
| `215` or `183` | Euston Road (Axiell) | Axiell sync | `AxC Euston Road` |
| `Deepstore` | Deepstore | Offsite (DS) | `AxC Deepstore` |
| starts `CLW` | Constantine London West | Axiell sync | `AxC Constantine London West` |

A location matching no rule falls through to the ordinary FOLIO code/name lookup
as its **leading code**, not as the raw `984 $b` value. There is no default, so a
leading code the tenant does not know fails the record.

### Defaults

Used when the record has no value for a resolved field.

| Field | Default |
| --- | --- |
| Material type | **None, the record fails instead** |
| Loan type | `Unavailable`, for an absent or unlisted `540 $a` |
| Item status | `Unavailable` |
| Holdings source | `MARC` |
| Identifier type | `Local identifier` |
| Administrative note label | `Axiell Current Location` |
| Item note types | `Axiell Current Location`, `Axiell Normal Location`, `Hazards note`, constants that must exist in the tenant |
| Instance status | `Synched by Axiell`, a constant that must exist in the tenant |
| Access statistical code | None: a pair outside the table gets no access code |
| **Location** | **None, the record fails instead** |

The location is deliberately the exception. It used to default to
`History of Medicine`, which meant an unmapped or unknown location produced a real,
plausible-looking, wrong shelf. It is now `required`, so such a record is reported
as an error for someone to act on.

## Full inbound MARC field map

Taken from `config.FIELDS`.

| CanonicalRecord field | MARC spec | Feeds |
| --- | --- | --- |
| `source_id` | `001` | record ids, `meta.source_id` |
| `title` | `245$a` | instance title |
| `object_number` | `035$a(AltRefNo)` | local identifier |
| `object_category` | `655$a` | material type |
| `current_location` | `852$b` | admin note, Axiell Current Location item note |
| `normal_location` | `984$b` | holdings/item permanent location, Axiell Normal Location item note |
| `access_category` | `506$f` | item status, access statistical code |
| `use_restriction` | `540$a` | item permanent loan type, access statistical code |
| `barcode` | `876$p` | item barcode |
| `hazards` | `986` ($b code, $a summary, repeatable) | Hazards item notes; read by `extract_hazards`, not listed in `config.FIELDS` |
| record selection | `351$c` | must be `ITEM` |
| harvest flag | `980$a` | must be present and non-empty |

## Code locations

- mapping config: `src/adapters/steps/axiell_folio_sync/mapping/config.py`
- builders: `src/adapters/steps/axiell_folio_sync/mapping/builders.py`
- MARC extraction: `src/adapters/steps/axiell_folio_sync/mapping/marc.py`
- payload contracts: `src/adapters/steps/axiell_folio_sync/mapping/payloads.py`
- mapping CSVs: `docs/axiell-folio-mappings/`, generated by
  `src/adapters/steps/axiell_folio_sync/mapping/csv_export.py` (see
  [the CSVs' README](axiell-folio-mappings/README.md))

Mapping version: `3.7.0` (`config.VERSION`).
