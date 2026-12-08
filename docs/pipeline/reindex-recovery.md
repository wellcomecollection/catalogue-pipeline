# Recovering a reindex

What to do when parts of a reindex fail or go missing. Everything here was learned during the migration-testing reindexes (wellcomecollection/platform#6445, wellcomecollection/platform#6505); the mechanisms are general.

## How work reaches the index

Works flow through works-source and works-identified (id-minter). The id-minter also appends each work to the `works_identified` Iceberg table, and the batch merger merges the components that changed since its last run into works-denormalised and images-initial. Ingest windows then carry them into works-indexed. The id-minter and the graph ingest are windowed: a scheduled tick covers a recent time slice (`indexed_at` in works-source for the id-minter, and `indexed_at` in works-denormalised and images-initial for the graph, ingest and inferrer). Windows only ever cover the recent past, so a document whose timestamp falls in a span the ticks have already passed (a late transform, a redrive, a quiesce period) is never picked up, and nothing fails or alarms because no stage saw an error. Compare stage counts (source vs identified, denormalised vs indexed) to find gaps; do not rely on alarms.

## Rules that hold everywhere

- **Replay with a fresh `StartExecution`, never Step Functions redrive.** Redrive resumes a stale execution with stale inputs and interacts badly with `waitForTaskToken` steps.
- **Un-quiescing does not backfill.** If the pipeline was quiesced while live transformers kept writing works-source, those works keep their original `indexed_at` and no window will ever cover the quiesce span. After re-enabling, run an explicit id-minter window replay across the whole quiesce period as a standard step, then confirm works-source equals works-identified.
- **App logs are not in CloudWatch.** The transformer, graph extractor and ingestor log groups hold only the fluentbit sidecar; per-record errors go to the shared logging cluster (`service-logs-*`, secrets under `shared/logging/`). An empty CloudWatch filter is a false negative.

## Resuming a paused OAI harvest

The OAI trigger has a lag breaker: it refuses to run when the last successful window ended more than the configured max lag ago (default 360 minutes; `MAX_LAG_MINUTES` for Axiell, `FOLIO_MAX_LAG_MINUTES` for Folio). A harvest paused for longer than that trips the breaker on its first scheduled run after resuming. The trigger emits one window from the cursor to now, so a single successful run catches up in full; the options, in order of preference: resume within the breaker's limit of the last harvest activity so it never trips; or bump the relevant `*_MAX_LAG_MINUTES` env var on the trigger lambda's environment for one scheduled tick and revert it. The lambda event cannot disable the check; `--enforce-lag` is only a local CLI option.

## Replaying id-minter windows

The id-minter state machine accepts an explicit window and job id:

```json
{"job_id": "replay-s01", "window": {"start_time": "...", "end_time": "..."}}
```

Pass an explicit `job_id`: the generated one is minute-granular, and concurrent replays collide on their S3 report names. Windows filter on `indexed_at`, so slices can be cut to arbitrary timestamps. Size slices by estimated identifier count rather than work count (throughput is identifier-bound, roughly 7,500 ids a second, and identifier density varies from ~2 per work for Axiell to over 100 for dense archives); ~250k identifiers per invocation is a good slice, and concurrency 6 worked best. A driver that halves and re-queues a timed-out slice recovers without loss.

## Failed graph ingest windows: check before replaying

A FAILED ingest execution has usually already written its batch, because the bulk write happens before version-conflict errors raise. Sample ids from works-denormalised within the window's time range and count them in works-indexed before replaying anything; in the 2026-07-31 recovery, 14 of 16 failed windows turned out to be complete.

## Late and redriven merges
Before replaying a window, check that no `graph-pipeline-ingestor` execution for it is still running. The replay's loader deletes the window's parquet files before writing its own, so an earlier indexer still reading them would fail on missing objects.

## Merging a work again

The batch merger merges a component only when one of its works has a new row in the `works_identified` table. To merge a work again, replay the id-minter for it in ids mode:

```json
{"jobId": "remerge-01", "sourceIdentifiers": ["Work[sierra-system-number/b1000001]"]}
```

The id-minter appends a row even when Elasticsearch already holds that version of the work. The batch merger then sees the component as changed, merges all of its works and images, and stamps a new `indexed_at` on each, so the next ingest window picks them up.

Re-injecting ids on the id-minter output topic (`pipeline_inject_messages.py`) does not do this, because the batch merger reads only the table.

`state.mergedTime` is the commit time of the table snapshot the batch merger read. It versions the writes to works-denormalised and to works-indexed, so an older merge never overwrites a newer one. It is not the time the work was written, which is why windows select on `indexed_at`.

A repair made directly in Elasticsearch does not reach the table, so the batch merger writes the old copy again the next time the component merges. Make the repair through the id-minter, or add the row to the table as well.

To merge every work again, delete the batch merger's baseline (see the [merger README](../../catalogue_graph/src/merger/README.md)).

## Searchability traps when verifying

- works-identified, works-denormalised and works-indexed are keyed by canonical work id; works-source is keyed like `Work[<scheme>/<value>]`. An mget by source id against the downstream indices always misses.
- `state.sourceIdentifier` and `otherIdentifiers` are `_source`-only in the pipeline indices; per-scheme counts need a full source scroll, not a query.
- Always run a positive control alongside any zero-result query; most "confirmed absent" results in the testing rounds came from querying unsearchable fields.
