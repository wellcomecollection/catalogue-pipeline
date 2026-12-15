"""
FOLIO payload contracts — the typed shape we send to the Inventory API.

These Pydantic models are the FOLIO *contract*: a malformed payload (missing or
ill-typed required field, typo'd key) fails at build time — before any OKAPI
call — instead of surfacing as a FOLIO 422. The builders in ``builders.py``
construct them; ``upsert`` serializes them.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class IdRef(BaseModel):
    """A FOLIO {"id": "<uuid>"} reference object."""

    id: str


class Status(BaseModel):
    name: str = "Available"


class Note(BaseModel):
    # A typed FOLIO item note. The builders set itemNoteTypeId directly. A note
    # carrying only a noteType name has it resolved later by
    # upsert.entities._resolve_item_note_types.
    model_config = ConfigDict(extra="allow")
    note: str
    itemNoteTypeId: str | None = None
    noteType: str | None = None
    staffOnly: bool = False


class Identifier(BaseModel):
    """A FOLIO instance identifier — a typed local/system number."""

    identifierTypeId: str
    value: str


class Instance(BaseModel):
    model_config = ConfigDict(extra="forbid")  # guard against typo'd keys in our code
    # Derived from the AxC GUID (see config._instance_id) and sent on create. There
    # is no hrid field: FOLIO generates it.
    id: str
    title: str
    source: str = "FOLIO"
    instanceTypeId: str
    identifiers: list[Identifier] | None = None
    # The Synched by Axiell instance status, the synced marker. Overwritten on update:
    # FOLIO allows one status, so a status set by hand is replaced.
    statusId: str
    # A selected record is never suppressed. Sending both flags on every write
    # is what restores a record suppressed when Harvest was unticked, and it
    # also clears a suppression set by hand in FOLIO, since FOLIO does not
    # record who set it. The instance is the only entity with staffSuppress.
    # The exception is discoverySuppress on a record Collections withholds.
    discoverySuppress: bool = False
    staffSuppress: bool = False


class Holdings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    instanceId: str  # the instance's derived id
    sourceId: str
    permanentLocationId: str
    # No formerIds: the sync finds the holdings by its derived id, and staff
    # reach the GUID through the instance, whose id it is.
    # Cleared on every write, as on the instance.
    discoverySuppress: bool = False


class Item(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    holdingsRecordId: str  # the holdings record's derived id
    status: Status = Field(default_factory=Status)
    materialType: IdRef
    permanentLoanType: IdRef
    permanentLocation: IdRef
    # From 876$p. None is dropped from the payload, keeping any barcode in FOLIO.
    barcode: str | None = None
    # Typed notes: the Axiell Current Location and Axiell Normal Location notes,
    # and one Hazards note per AxC hazard. The upsert replaces notes of the
    # types the sync owns and keeps every other note.
    notes: list[Note] | None = None
    # Plain untyped strings; no tenant note type needed.
    administrativeNotes: list[str] | None = None
    # The access statistical code from 506$f and 540$a when the pair maps to
    # one, otherwise empty. Merged on update, keeping codes set in FOLIO. No
    # formerIds: the FOLIO transformer reads an item's formerIds as its Sierra
    # item number.
    statisticalCodeIds: list[str] | None = None
    # Cleared on every write, as on the instance.
    discoverySuppress: bool = False


class PayloadMeta(BaseModel):
    """Metadata attached to a mapped payload set."""

    source_id: str
    mapping_version: str
    deleted: bool = False
    # Not published to the web, or ticked for deletion, in Collections.
    withheld: bool = False
    # The tenant ids of every access statistical code the mapping can set (see
    # config.ACCESS_STATISTICAL_CODES). The upsert replaces any of these already
    # on the item with the one the payload carries, and keeps every other code.
    access_statistical_code_ids: list[str] = Field(default_factory=list)
    # The tenant ids of the item note types the sync owns (see
    # config.SYNC_ITEM_NOTE_TYPES). The upsert removes every note of these types
    # already on the item before adding the payload's, so a type the payload no
    # longer carries, such as a hazard removed in AxC, is cleared too.
    item_note_type_ids: list[str] = Field(default_factory=list)


class MappedPayloads(BaseModel):
    """The complete output of :func:`builders.select_and_build`."""

    instance: Instance
    holdings: Holdings
    item: Item
    meta: PayloadMeta
