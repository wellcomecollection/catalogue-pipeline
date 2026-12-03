# folio-inventory

Reads FOLIO's `inventory-hierarchy/items-and-holdings` records and decides the access
condition of each item, for the catalogue pipeline's FOLIO enrichment and transformer
and for the items API.

Both read the same endpoint and must agree on every item: an item that the index says
is requestable and the items API says is not, or the reverse, is a bug in one of them
([platform#6654](https://github.com/wellcomecollection/platform/issues/6654)). The one
exception is an item with an open request on it, such as a hold another reader has
placed: only the items API checks for open requests (the `open_request` column), so it
shows that item as unavailable while the index still shows it as requestable. So the
parsing, the location typing and the decision table live here once.

- `decode` splits a response body into its records.
- `models` parses and validates them.
- `item_status` says which items are shown and which are still on order, and so which
  items' locations are typed.
- `locations` types an item's location, including the bound-with fallback.
- `access_rules` applies the decision table in `access_rules/rules.csv`. Its
  `open_request` input is set only by the items API.

Results are the catalogue's ids and types as plain values, such as `closed-stores` or
`OnlineRequest`, and each consumer maps them onto its own models.

The pipeline depends on this as a path dependency. The items API pins it by commit:

```toml
folio-inventory = { git = "https://github.com/wellcomecollection/catalogue-pipeline", subdirectory = "catalogue_graph/packages/folio_inventory", rev = "<sha>" }
```

A change here reaches the index at the next reindex and the items API when it bumps the
pin, so the two should be released together.
