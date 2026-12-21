# Axiell to FOLIO sync

The sync copies item-level records from Axiell Collections into FOLIO Inventory, so that archive items catalogued in Collections can be requested and circulated in FOLIO, and so that digitisation can find them there. Each Axiell record becomes three FOLIO records: an instance, a holdings record and an item. Collections remains the master copy, and the sync overwrites the fields it owns on every change.

This step writes to FOLIO. It is separate from the [FOLIO adapter](../../extractors/oai_pmh/folio/README.md), which reads FOLIO records into the catalogue pipeline, and from the FOLIO enrichment step (`steps/oai_pmh/folio_enrich.py`).

The original design is [RFC 090: CMS to LMS Sync](https://github.com/wellcomecollection/docs/tree/main/rfcs/090-axiell-folio-sync). The code has moved on from it in places, most of all in how FOLIO records are identified, and this README describes what the code does now. The field-by-field mapping is in [Axiell to FOLIO field mappings](../../../../docs/axiell-folio-field-mappings.md), and a C4 container view for readers outside the team is on the [architecture page](https://github.com/wellcomecollection/docs/blob/main/architecture/services/catalogue_pipeline/axiell_folio_sync.md).

## Where it runs

There are two Axiell systems and three FOLIO environments. Each Axiell system syncs to its FOLIO counterpart.

| Axiell source | Adapter | FOLIO target | Status |
| --- | --- | --- | --- |
| Collections UAT | `axiell_uat` | FOLIO test environment (EBSCO hosted) | Writing on every adapter run |
| Collections live | `axiell` | FOLIO production (EBSCO hosted) | Off: Terraform `live_sync_enabled = false` removes the trigger |
| Collections live, by hand | | FOLIO dev sandbox (our own, in the catalogue VPC) | Only when `folio_dev_target_enabled` is set; see [the dev instance guide](../../../../docs/axiell-folio-sync-lambda-dev-instance.md) |

UAT is a copy of live, so UAT records share GUIDs with live ones. The Lambda therefore holds every UAT run to the test environment whatever the event or `FOLIO_TARGET` say (`SOURCE_FOLIO_TARGETS`). Production writes are not switched on yet, so a run that targets production is always a dry run.

## Context

```mermaid
flowchart LR
    staff(["Staff"])
    axc["Axiell Collections"]
    subgraph platform["Platform AWS account"]
        adapter["Axiell adapter"]
        tables[("Adapter tables")]
        bus(["Event bus"])
        sfn["State machine"]
        lambda["Sync Lambda"]
        reports[("Run reports")]
        alerts(["Alerts"])
    end
    folio["FOLIO"]
    slack(["Slack"])
    staff -->|catalogue| axc
    adapter -->|harvest| axc
    adapter --> tables
    adapter -->|completed| bus
    bus --> sfn --> lambda
    lambda -->|read| tables
    lambda -->|write| folio
    lambda --> reports
    lambda --> alerts
    sfn --> alerts
    alerts --> slack
```

The Axiell adapter harvests Collections over OAI-PMH every 15 minutes and writes each window's changes to its Iceberg tables in S3 Tables. Its completed event on the pipeline's EventBridge bus starts the sync, which writes to FOLIO Inventory through the OKAPI API. Run reports go to S3, and failed records and failed runs are posted to Slack through SNS and AWS Chatbot.

Downstream of FOLIO, the FOLIO adapter harvests the synced records back into the catalogue pipeline, and Goobi finds them through FOLIO's Z39.50 server when digital production create a process (RFC 091).

## How a run works

1. The Axiell adapter harvests a 15-minute window from Collections over OAI-PMH, writes the changed records to its Iceberg table as a changeset, runs its reconcile step, and emits `axiell.adapter.completed` (or `axiell_uat.adapter.completed`) with the run's `changeset_ids`, `job_id` and `transformer_type`.
2. An EventBridge rule per source starts the sync state machine, which invokes the Lambda (`adapters.steps.axiell_folio_sync.axiell_folio_sync.lambda_handler`). The state machine also decides the run's FOLIO target and whether it is a dry run (see [Dry runs](#dry-runs)).
3. The Lambda logs in to FOLIO and loads the tenant's reference data (locations, material types, loan types, instance statuses and so on) into `RefCache`, which is loaded afresh on every run.
4. It reads the changed rows for those changesets through `AxiellChangesetReader`, using the source adapter's own config (`AXIELL_CONFIG` or `AXIELL_UAT_CONFIG`). The same reader supplies the adapter's deletion facts.
5. The first pass decides what to do with each changed record and writes it to FOLIO (see [Which records are synced](#which-records-are-synced)).
6. The second pass actions records deleted in Collections (see [Deletions](#deletions)).
7. The run writes one JSON report to S3, publishes CloudWatch metrics, and posts a summary of any failed records to Slack.

```mermaid
sequenceDiagram
    participant A as Axiell adapter
    participant E as EventBridge
    participant S as State machine
    participant L as Sync Lambda
    participant T as Adapter tables
    participant F as FOLIO
    participant R as S3 and Slack
    A->>T: write changeset
    A->>E: axiell.adapter.completed
    E->>S: start execution
    S->>L: invoke
    L->>F: log in, load ref data
    L->>T: read changes and deletions
    loop each changed record
        L->>F: create or update
    end
    loop each deleted GUID
        L->>F: delete item, holdings, instance
    end
    L->>R: report and failures
```

## Which records are synced

A record is synced when it is item-level (MARC `351 $c` is `ITEM`) and has Harvest ticked in Collections (MARC `980 $a` present). Records at any other level are skipped.

```mermaid
flowchart TD
    start["Changed record"] --> level{"Item level?"}
    level -->|no| skip["Skipped"]
    level -->|yes| harvest{"Harvest ticked?"}
    harvest -->|no| unflag["Suppressed"]
    harvest -->|yes| maps{"Maps?"}
    maps -->|yes| withheld{"Withheld?"}
    withheld -->|no| write["Written, visible"]
    withheld -->|yes| hidden["Written, hidden"]
    maps -->|no| failwithheld{"Withheld?"}
    failwithheld -->|yes| hidewithheld["Hidden"]
    failwithheld -->|no| missing{"Field missing?"}
    missing -->|yes| hide["Hidden, up to 50 a run"]
    missing -->|no| leave["Left as it was"]
```

In the diagram, withheld means not published to the web or ticked for deletion, a missing field means no title, material type or normal location, and hidden means the record's existing FOLIO records are hidden from discovery but stay visible to staff. The sections below give the MARC fields and the details.

### Harvest unticked

An item-level record without the harvest flag has its FOLIO records suppressed (`suppress_by_guid`), never deleted, so unticking Harvest takes it out of FOLIO and ticking it again restores it. Every upsert clears the suppression flags. These are counted in `unflagged`.

### Withheld

A record that is not published to the web (MARC `981 $a` is `no`) or is ticked for deletion (MARC `985 $a`) is still synced, with `discoverySuppress` set on all three FOLIO records and `staffSuppress` left clear. Staff can work with it and the public catalogue does not show it. Publishing the record clears the flag on the next run. The two checkbox rules are the Axiell transformer's own (`transformers/axiell/publish_to_web.py`). These are counted in `withheld`.

### Fails to map

A record that fails to map is not written. FOLIO would keep the last good sync, which may no longer be true, because the record may have been closed or withheld in the same edit. Whether its existing FOLIO records are hidden from discovery (`hide_by_guid`) depends on the record and the error, as below. Hidden records stay visible to staff until the record is corrected in Collections. These records are counted in `failed`, and in `unmapped_hidden` when something was hidden.

A withheld record that fails to map is hidden whatever the error, because it should not be in the public catalogue. These hides are not capped.

A published record without a title, material type or normal location is hidden too. A harvest that lost a mandatory field would fail every record this way, so one run hides at most 50 published records for a missing field (`MAX_MISSING_FIELD_HIDES`). The rest are left as they were, counted in `unmapped_hide_capped` and logged as errors. Records an earlier attempt already hid count towards the 50, so a retry does not hide more.

A published record that has every mandatory field but fails for another reason is not hidden. A value missing from a mapping table or from the FOLIO tenant may be a fault in the table, the tenant or a deploy rather than in the record, and hiding on it could hide every synced record. The record is reported to Collections Information.

The sync and the Axiell transformer differ in two places. A record with no recognisable `981 $a` fails with a mapping error and its FOLIO records are left alone, because the Collections stylesheet emits the marker on every record and its absence points to a harvest fault. The transformer suppresses such a record. The transformer also suppresses `AMSG` resource guides, which the sync does not check for.

## How FOLIO records are identified

Every FOLIO id comes from the record's Axiell GUID (MARC `001`, itself a UUID). The instance takes the GUID as its id, and the holdings and item take a UUIDv5 derived from the GUID (`mapping/config.py`). The ids and the links between the three records are computed before anything is written, so a run can be replayed safely: the sync looks each record up by id, then creates or updates it.

The sync sends no hrid, so FOLIO assigns one from the tenant's sequence. The GUID is not written anywhere else in FOLIO; staff reach it through the instance, whose id it is. The instance carries the `Synched by Axiell` instance status, which marks it as mastered in Collections.

Records are written in instance, holdings, item order. If a later write fails, the sync deletes what it created earlier in that record's write, on a best-effort basis. On update, the sync replaces the identifiers and item notes of the types it writes, the access statistical codes it sets, and its own location administrative note, and keeps everything else added in FOLIO. An identifier or item note of one of the sync's own types, today the "Local identifier" type and the item note types the mapping sets, is overwritten even if it was edited in FOLIO. The item status follows Collections only while FOLIO holds a status the sync itself sets (`SYNC_ITEM_STATUSES`). Once circulation has moved an item to another status, such as Checked out, the update leaves FOLIO's status alone, so a sync cannot undo a loan or request.

## Deletions

A record hard deleted in Collections reaches the sync in one of two ways, and both are actioned in the second pass, after every upsert (wellcomecollection/platform#6833).

- **A tombstone**, when the record's collectId is not reused. The adapter writes `deleted=true` when the OAI-PMH server reports the record deleted, and keeps its last content. The sync takes the GUID from that content's `001` and drops any GUID that another record still holds in the reconciler store (`guids_held_by_other_records`), since acting on it would delete that record's FOLIO records. A tombstone with no content cannot have been synced and is passed over.
- **A deletion fact**, when the collectId is reused for a new record. The adapter's reconcile step writes the superseded GUID to Iceberg before the completed event fires, so the sync picks it up in the same run (see [Axiell deletion reconciliation](../../transformers/README.md#axiell-deletion-reconciliation)). `iter_deletions()` re-checks each fact against the current reconciler mappings and drops any GUID a live record has reclaimed.

The sync then works child first, item, holdings and instance, in one of two modes:

| Mode | Set by | What it does |
| --- | --- | --- |
| Hard delete | `HARD_DELETE`, `true` in Terraform, as agreed with Collections Information | `delete_by_guid` deletes all three records. FOLIO enforces referential integrity, so the cascade stops before the parent if a child delete fails. A 404 counts as done, so repeated facts are safe. |
| Suppress | `HARD_DELETE=false`, the code default | `suppress_by_guid` sets `discoverySuppress` on all three and `staffSuppress` on the instance, the only one of the three with that field. Records already suppressed are reported as `already_suppressed` and not written. |

The event's `hard_delete` field overrides `HARD_DELETE` for a single run. A failure on one GUID is recorded as an error and does not stop the run.

## Dry runs

A dry run builds every payload and plans every write, and logs and reports them, but writes nothing to FOLIO. It still reads from FOLIO, so it needs valid credentials.

The state machine passes `dry_run = false` for UAT runs, so they write to the test environment. Other runs get no `dry_run` unless the event sets one, so the Lambda's `DRY_RUN` default applies, and Terraform keeps that `true` while the default target is production. Separately, the Lambda keeps every production run dry whatever the event or `DRY_RUN` say, until production writes are switched on.

## Run reports and failures

Each run writes one JSON report to `s3://wellcomecollection-axiell-folio-sync-manifests/manifests/<source>/<job_id>.json`, where the source is `axiell` or `axiell_uat` because the two adapters' runs share job ids. Reports expire after 365 days (`manifest_retention_days`). Dry runs write a report too, so a dry run can be checked before writes are switched on. The report holds the counts, every synced record with the FOLIO id and action for each of its three records, every deletion with its `reason` (`superseded`, `tombstone`, `unflagged` or `unmapped`), every error with the stage it failed at, and the FOLIO account the run used.

Each error carries a `reason` that names the cause without the record's own values, such as `Missing normal location (MARC 984$b)`, so records that failed for the same cause share one (`failures.py`). It also carries the Axiell record id and object number, which is how staff find the record in Collections.

When a run that wrote to FOLIO has failures, `failure_notifier.py` posts a summary to Collections Information's Slack channel through AWS Chatbot (`infra/adapters/axiell_folio_sync_notifications.tf`). It groups the failures by reason, largest group first, shows up to 10 records under each of up to 10 reasons, and links to the full list as an HTML page and a CSV written beside the report (`failure_report.py`). Dry runs post nothing. A posting error is logged and does not fail the run, because failing after the writes would make Step Functions retry the whole changeset.

With `FAILURE_SLACK_TOKEN_PARAM` and `FAILURE_SLACK_CHANNEL_ID` set and a bot token in SSM, the run instead uploads the CSV and the HTML page to that channel as a Slack app's bot (`clients/slack_file_uploader.py`), with the summary as their comment, so the full list opens without an AWS sign-in, and nothing is written to S3. Whenever Slack does not post, because the token is still the placeholder, the token cannot be read, or the upload fails (for example `not_in_channel` when the bot has not been invited, a revoked token or a rate limit), the run writes the two files to S3 and posts the Chatbot summary with links to them, as above.

A failed record does not fail the run. A run that fails as a whole (the FOLIO login, the adapter read, a Lambda timeout) fails its Step Functions execution, which alarms in the platform channel (`cloudwatch.tf` in the module). Such a run writes no report, so start from the execution's error and the log group `/aws/stepfunctions/axiell-folio-sync-adapter-pipeline`. A timeout is not retried, because each attempt starts the changeset from the beginning; other Lambda errors are retried up to three times.

## Activity log

The activity log has one line per FOLIO write: the time, the FOLIO instance, the account, the action, the record type, the FOLIO id, and the Axiell record and changeset it came from. A run that is not dry appends its lines to the Iceberg table `axiell_folio_sync.activity_log` in the S3 table bucket `wellcomecollection-axiell-folio-sync-activity-log` while it runs (`activity_log_store.py`). The table is append-only, partitioned by month, and nothing in it expires.

- Lines are flushed every 100 lines, after every record once the Lambda has less than 30 seconds left, and at the end of the run. A run killed at the Lambda limit keeps its writes up to the last flush, although it writes no report.
- Each line carries the run's `job_id` and `source`, and its `attempt_id` (the Step Functions execution name and the Lambda request id), so a retried run shows as a second attempt. `seq` is the line's place in its attempt, and `row_id` is derived from the two.
- A commit that clashes with another run's is retried on fresh metadata, up to five times. If the append still fails, the run carries on, the lines stay only in the run report, and the `activity_log_append_failed` metric raises an alarm.
- Dry runs are not appended. Their reports still hold the writes they would have made.

The run report builds the same lines (`report.activity_log()`), from the same function. To write the log as CSV for a time window, from the table:

```bash
AWS_PROFILE=platform-developer uv run python scripts/axiell_folio_activity_log.py \
  --from 2026-12-01 --to 2027-01-01 --folio-target test --out activity.csv
```

A line appended twice is written once, and lines are in the order the writes were made. `--reports` reads run reports instead, which is how a dry run's log is produced. The table is created once, and loaded with the reports written before it, by `scripts/backfill_axiell_folio_activity_log.py`, because the Lambda has no rights to create it.

## Configuration

Terraform sets these environment variables on the Lambda.

| Env var | Description |
| --- | --- |
| `OKAPI_SECRET_PARAM` | SSM path to the production OKAPI credentials |
| `OKAPI_TEST_SECRET_PARAM` | The same, for the test environment |
| `OKAPI_DEV_SECRET_PARAM` | The same, for the dev sandbox; set only when it is enabled |
| `FOLIO_TARGET` | `prod`, `test` or `dev`, used when the event names none; `test` in code, `prod` in Terraform |
| `MANIFEST_S3_BUCKET` | Bucket for run reports |
| `ACTIVITY_LOG_TABLE_BUCKET` | S3 table bucket holding the activity log table; unset appends nothing |
| `DRY_RUN` | Default dry-run behaviour; the event overrides it |
| `HARD_DELETE` | Delete rather than suppress in the second pass; `false` in code, `true` in Terraform; the event overrides it |
| `FAILURE_NOTIFICATION_TOPIC_ARN` | Chatbot SNS topic for the failed-records summary; unset posts nothing |
| `FAILURE_NOTIFICATION_SLACK_GROUP_ID` | Slack user group the summary mentions; unset mentions no one |
| `FAILURE_SLACK_TOKEN_PARAM` | SSM SecureString holding the Slack app's bot token, for uploading the failed-records CSV and HTML page; unset, or a value not starting `xoxb-`, keeps the S3 and Chatbot path |
| `FAILURE_SLACK_CHANNEL_ID` | Slack channel the CSV and HTML page are uploaded to; needed with `FAILURE_SLACK_TOKEN_PARAM` |

The OKAPI credentials are SecureString JSON (`url`, `tenant`, `username`, `password`) in SSM. Terraform seeds them with placeholders and the real values are set by hand.

| Parameter | Target |
| --- | --- |
| `/catalogue_pipeline/axiell-folio-sync/okapi_credentials` | Production |
| `/catalogue_pipeline/axiell-folio-sync/okapi_credentials_test` | Test environment |
| `/catalogue_pipeline/axiell-folio-sync/okapi_credentials_dev` | Dev sandbox |

For local runs from the live adapter, `OKAPI_URL`, `OKAPI_TENANT`, `OKAPI_USERNAME` and `OKAPI_PASSWORD` override the SSM fields, and SSM is skipped if all four are set. A UAT run refuses these overrides, so that a UAT run cannot be pointed at another FOLIO environment; leave them unset and set `OKAPI_TEST_SECRET_PARAM` to the test parameter instead.

## Running locally

Set the `OKAPI_*` overrides first for the live examples, and only `OKAPI_TEST_SECRET_PARAM` for the UAT one.

```bash
# Dry run against 5 sample records from the production S3 Tables catalog
AWS_PROFILE=platform-developer uv run python -m adapters.steps.axiell_folio_sync.axiell_folio_sync \
  --use-cli --job-id local-test-1 --sample-limit 5 --use-rest-api-table

# Specific changesets; pass --live to write to FOLIO
AWS_PROFILE=platform-developer uv run python -m adapters.steps.axiell_folio_sync.axiell_folio_sync \
  --use-cli --job-id my-job-123 --changeset-ids CHANGESET_ID --use-rest-api-table

# From the UAT adapter's table, always to the FOLIO test environment
AWS_PROFILE=platform-developer uv run python -m adapters.steps.axiell_folio_sync.axiell_folio_sync \
  --use-cli --job-id uat-test-1 --source axiell_uat --sample-limit 5 --use-rest-api-table
```

## Module layout

| Module | Responsibility |
| --- | --- |
| `axiell_folio_sync.py` | Lambda, ECS and CLI entrypoints; builds the real dependencies |
| `axiell_adapter_read.py` | Reads changed rows and deletion facts from the adapter store |
| `run_axiell_folio_sync.py` | The select, map and upsert loop over adapter rows |
| `mapping/` | MARCXML to FOLIO payloads and record selection: `marc` (MARCXML parsing and `CanonicalRecord`), `config` (field table and id derivation), `builders`, `payloads` |
| `folio/` | FOLIO client seam: `okapi` (credentials), `callables` (the `FolioInventoryOps` protocol), `ref_cache` (tenant reference data) |
| `upsert/` | FOLIO writes: `entities` (single-record operations), `writer` (create and update), `reconcile` (suppress and delete cascades) |
| `results.py` | Upsert outcome models |
| `models.py`, `report.py` | Event, response and report models; the S3 report and CloudWatch metrics |
| `failures.py`, `failure_report.py`, `failure_notifier.py` | Failure reasons, the HTML and CSV lists, and the Slack summary |
| `activity_log_store.py` | The activity log table, its buffered writer, and reading it back |

The OKAPI HTTP client is in [`clients/folio_client`](../../../clients/folio_client/).

## Infrastructure and deployment

Terraform is in [`infra/adapters/modules/axiell_folio_sync`](../../../../infra/adapters/modules/axiell_folio_sync/), called from `infra/adapters/main.tf`. It holds the Lambda, the state machine, the EventBridge rules, the report bucket, the SSM parameters, the alarms and IAM. The Lambda runs outside a VPC, since the EBSCO-hosted environments are public SaaS, and joins the catalogue VPC only when the dev sandbox target is enabled.

The Lambda runs the shared `unified_pipeline_lambda` image with its entrypoint overridden. Merging to main builds the image, and the catalogue pipeline deploy workflow points the function at the `prod` tag along with the other adapter Lambdas. To try unmerged code, push a `:dev` image with `./scripts/deploy_lambda.sh axiell-folio-sync-adapter-lambda`; the next deploy from main replaces it.
