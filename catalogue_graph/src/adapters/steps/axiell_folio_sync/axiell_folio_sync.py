"""Axiell to Folio sync step.

Triggered by ``axiell.adapter.completed`` and ``axiell_uat.adapter.completed``
EventBridge events. Reads changed records from the Iceberg adapter table of the
adapter that sent the event, maps them via MARCXML → FOLIO Inventory payloads,
and upserts (Instance → Holdings → Item) via OKAPI.

This is the FOLIO *outbound* (write) path and is distinct from the FOLIO adapter
enrichment step (``oai_pmh/folio_enrich.py``), which reads FOLIO into an internal
Iceberg store. The two share nothing beyond the name "folio".

Event shape (from EventBridge axiell.adapter.completed event):
  {
    "changeset_ids": ["id1", "id2"],
    "job_id": "adapter-job-xyz-123",
    "transformer_type": "axiell",
    "dry_run": true,
    "sample_limit": 50,
    "folio_target": "dev"
  }

``transformer_type`` names the source: "axiell" (the live system, the default)
or "axiell_uat". The adapter table is read via that adapter's own config and
``AxiellChangesetReader``, which selects the S3 Tables catalog in the Lambda and
a local sqlite catalog for local runs, so no Iceberg-specific env vars. A UAT run
always targets the test environment (see ``resolve_source_target``).

Environment variables (injected by Terraform):
  OKAPI_SECRET_PARAM     — SSM path to {"url":…, "tenant":…, "username":…, "password":…}
  OKAPI_TEST_SECRET_PARAM  the same, for the EBSCO test environment
  OKAPI_DEV_SECRET_PARAM — the same, for the folio-dev-server sandbox (only set
                           when the dev target is enabled in Terraform)
  MANIFEST_S3_BUCKET     — S3 bucket name for JSON run reports
  AWS_REGION             — e.g. eu-west-1 (set automatically in Lambda)
  DRY_RUN                — default "true"; event.dry_run overrides. Neither
                           applies to prod, which is always a dry run
  HARD_DELETE            — default "false" (suppress), set "true" by Terraform;
                           event.hard_delete overrides
  FOLIO_TARGET           — default "test"; event.folio_target overrides. "dev"
                           targets the sandbox, and reaching it needs the Lambda
                           VPC-attached to the sandbox subnet (see
                           docs/axiell-folio-sync-lambda-dev-instance.md).
  FAILURE_NOTIFICATION_TOPIC_ARN
                           Chatbot SNS topic for the failed-records summary.
                           Unset means no summary is posted
  FAILURE_NOTIFICATION_SLACK_GROUP_ID
                           Slack user group the summary mentions. Unset
                           mentions no one
  ACTIVITY_LOG_TABLE_BUCKET
                           S3 table bucket holding the activity log table.
                           Unset means a run appends no activity log lines

For local runs, OKAPI_URL / OKAPI_TENANT / OKAPI_USERNAME / OKAPI_PASSWORD
override the corresponding SSM fields (and skip SSM if all are set).
"""

from __future__ import annotations

import argparse
import json
import os
import uuid
from typing import Any

import structlog

from adapters.steps.axiell_folio_sync.activity_log_store import (
    ActivityLogWriter,
    activity_log_table_builder,
)
from adapters.steps.axiell_folio_sync.axiell_adapter_read import read_rows
from adapters.steps.axiell_folio_sync.failure_notifier import (
    FailureNotifier,
    SlackUpload,
    load_slack_token,
)
from adapters.steps.axiell_folio_sync.folio import RefCache
from adapters.steps.axiell_folio_sync.folio.okapi import (
    load_okapi_config,
    resolve_folio_target,
)
from adapters.steps.axiell_folio_sync.models import (
    AxiellFolioSyncEvent,
    AxiellFolioSyncResponse,
    FolioTarget,
    SyncSource,
)
from adapters.steps.axiell_folio_sync.run_axiell_folio_sync import run_sync
from clients.folio_client import FolioClient, FolioInventoryClient, ssl_context_from_env
from utils.logger import ExecutionContext, get_trace_id, setup_logging
from utils.steps import ecs_handler

logger = structlog.get_logger(__name__)

PIPELINE_STEP = "axiell_folio_sync"

# Sources held to one FOLIO target whatever the event or FOLIO_TARGET say. UAT
# records share GUIDs with live ones, so they must only ever reach the test
# environment. A source not listed here resolves its target as usual.
SOURCE_FOLIO_TARGETS: dict[SyncSource, FolioTarget] = {"axiell_uat": "test"}


def resolve_source_target(
    source: SyncSource, event_folio_target: FolioTarget | None
) -> FolioTarget:
    """The FOLIO target for a run from ``source``.

    A source in SOURCE_FOLIO_TARGETS always gets its fixed target, and an event
    asking for another one is logged and ignored. Any other source falls back to
    :func:`resolve_folio_target`.
    """
    fixed = SOURCE_FOLIO_TARGETS.get(source)
    if fixed is None:
        return resolve_folio_target(event_folio_target)
    if event_folio_target is not None and event_folio_target != fixed:
        logger.warning(
            "folio_target ignored; this source has a fixed target",
            source=source,
            requested=event_folio_target,
            folio_target=fixed,
        )
    return fixed


def resolve_dry_run(event_dry_run: bool | None, folio_target: FolioTarget) -> bool:
    """Whether the run is a dry run. Production is always a dry run. Other
    targets use the event's value if it sets one, else the DRY_RUN env var
    (default true).

    Production writes are not switched on yet, so neither the event nor
    DRY_RUN can turn them on. Remove the prod check at production switch-on.
    """
    if folio_target == "prod":
        if event_dry_run is False:
            logger.warning("dry_run=false ignored for prod; prod is always a dry run")
        return True
    if event_dry_run is not None:
        return event_dry_run
    return os.environ.get("DRY_RUN", "true").lower() not in ("false", "0", "no")


# ── entry points ──────────────────────────────────────────────────────────────


def activity_log_writer(
    event: AxiellFolioSyncEvent,
    *,
    source: SyncSource,
    dry_run: bool,
    use_rest_api_table: bool,
    execution_context: ExecutionContext | None,
    lambda_context: Any | None,
) -> ActivityLogWriter | None:
    """The writer for the run's activity log, or None when nothing is appended.

    A dry run appends nothing: production runs are always dry, so its lines
    would fill the table with writes that never happened. The run report still
    holds them. The attempt is the execution name and the Lambda request id, so
    a Step Functions retry of a run is told apart from the first attempt.
    """
    bucket = os.environ.get("ACTIVITY_LOG_TABLE_BUCKET")
    if dry_run or not bucket:
        return None
    request_id = execution_context.trace_id if execution_context else str(uuid.uuid4())
    builder = activity_log_table_builder(bucket)
    return ActivityLogWriter(
        # The table is created once, outside the Lambda, which has no rights to
        # create it. A local catalog is created on first use.
        lambda: builder.get_table(
            use_rest_api_table, create_if_not_exists=not use_rest_api_table
        ),
        job_id=event.job_id,
        source=source,
        attempt_id=f"{event.execution_name or event.job_id}/{request_id}",
        remaining_ms=getattr(lambda_context, "get_remaining_time_in_millis", None),
    )


def handler(
    event: AxiellFolioSyncEvent,
    *,
    use_rest_api_table: bool = True,
    execution_context: ExecutionContext | None = None,
    lambda_context: Any | None = None,
) -> AxiellFolioSyncResponse:
    """Build the real dependencies (OKAPI client, ref cache, adapter rows) and
    hand them to :func:`run_sync`.

    ``lambda_context`` gives the activity log writer the Lambda's remaining
    time, so it can flush before the run is killed.
    """
    setup_logging(execution_context)

    source: SyncSource = event.transformer_type or "axiell"
    if source == "axiell_uat" and any(
        os.environ.get(name)
        for name in ("OKAPI_URL", "OKAPI_TENANT", "OKAPI_USERNAME", "OKAPI_PASSWORD")
    ):
        raise ValueError(
            "UAT syncs cannot use unscoped OKAPI credential overrides; "
            "unset OKAPI_URL, OKAPI_TENANT, OKAPI_USERNAME and OKAPI_PASSWORD "
            "and configure OKAPI_TEST_SECRET_PARAM instead."
        )
    folio_target = resolve_source_target(source, event.folio_target)
    dry_run = resolve_dry_run(event.dry_run, folio_target)
    env_hard_delete = os.environ.get("HARD_DELETE", "false").lower() in (
        "true",
        "1",
        "yes",
    )
    hard_delete = (
        event.hard_delete if event.hard_delete is not None else env_hard_delete
    )
    manifest_bucket = os.environ.get("MANIFEST_S3_BUCKET")
    # Unset means no failure summary is posted.
    failure_topic = os.environ.get("FAILURE_NOTIFICATION_TOPIC_ARN")
    failure_group = os.environ.get("FAILURE_NOTIFICATION_SLACK_GROUP_ID")
    # Both set means the CSV and HTML page of failures are uploaded to Slack as
    # a bot. While the token holds its placeholder, they are written to S3 and
    # linked from the Chatbot summary; after a failed upload, the Chatbot
    # summary links to the run report instead.
    slack_token_param = os.environ.get("FAILURE_SLACK_TOKEN_PARAM")
    slack_channel = os.environ.get("FAILURE_SLACK_CHANNEL_ID")
    slack_upload = (
        SlackUpload(slack_channel, lambda: load_slack_token(slack_token_param))
        if slack_token_param and slack_channel
        else None
    )

    okapi = load_okapi_config(folio_target)
    # Logged so a run's manifest can always be tied back to the instance it hit.
    logger.info(
        "folio target resolved",
        source=source,
        folio_target=folio_target,
        url=okapi["url"],
    )
    client = FolioClient(
        okapi["url"].rstrip("/"),
        okapi["tenant"],
        username=okapi["username"],
        password=okapi["password"],
        ssl_context=ssl_context_from_env(),
    )
    inventory = FolioInventoryClient(client)
    ref_cache = RefCache(inventory).load()

    rows, deletions, tombstones = read_rows(
        event.changeset_ids or None,
        event.sample_limit,
        use_rest_api_table=use_rest_api_table,
        source=source,
    )
    logger.info(
        "adapter_read complete",
        rows=len(rows),
        deletions=len(deletions),
        tombstones=len(tombstones),
    )

    activity_log = activity_log_writer(
        event,
        source=source,
        dry_run=dry_run,
        use_rest_api_table=use_rest_api_table,
        execution_context=execution_context,
        lambda_context=lambda_context,
    )
    try:
        return run_sync(
            event,
            rows,
            ref_cache,
            inventory,
            dry_run=dry_run,
            folio_target=folio_target,
            folio_account=okapi["username"],
            manifest_bucket=manifest_bucket,
            deletions=deletions,
            tombstones=tombstones,
            hard_delete=hard_delete,
            activity_log=activity_log,
            failure_notifier=(
                FailureNotifier(
                    failure_topic,
                    slack_group_id=failure_group,
                    slack_upload=slack_upload,
                )
                if failure_topic
                else None
            ),
        )
    finally:
        # A run that raises still keeps the writes up to the record that failed.
        if activity_log is not None:
            activity_log.close()


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    execution_context = ExecutionContext(
        trace_id=get_trace_id(context),
        pipeline_step=PIPELINE_STEP,
    )
    return handler(
        AxiellFolioSyncEvent.model_validate(event),
        use_rest_api_table=True,
        execution_context=execution_context,
        lambda_context=context,
    ).model_dump(mode="json")


def ecs_task_handler(
    event: AxiellFolioSyncEvent,
    execution_context: ExecutionContext,
) -> AxiellFolioSyncResponse:
    """ECS task handler invoked by the ecs_handler utility (waitForTaskToken)."""
    return handler(event, use_rest_api_table=True, execution_context=execution_context)


def event_validator(raw_input: str) -> AxiellFolioSyncEvent:
    return AxiellFolioSyncEvent.model_validate(json.loads(raw_input))


def local_handler(parser: argparse.ArgumentParser) -> None:
    """Run the sync step from the command line for development / smoke-testing.

    Dry-run by default; pass --live to write to FOLIO.
    """
    parser.add_argument("--job-id", required=True, help="Unique job identifier")
    parser.add_argument(
        "--changeset-ids",
        nargs="+",
        metavar="ID",
        help="Specific changeset IDs to process (overrides --sample-limit)",
    )
    parser.add_argument(
        "--sample-limit",
        type=int,
        default=5,
        help="Max records to read when no changeset ids are given",
    )
    parser.add_argument(
        "--live", action="store_true", help="Disable dry-run and write to FOLIO"
    )
    parser.add_argument(
        "--hard-delete",
        action="store_true",
        help=(
            "Hard-delete (not suppress) FOLIO records for superseded GUIDs and "
            "tombstones"
        ),
    )
    parser.add_argument(
        "--use-rest-api-table",
        action="store_true",
        help="Read from the S3 Tables catalog instead of the local sqlite catalog",
    )
    parser.add_argument(
        "--source",
        choices=["axiell", "axiell_uat"],
        default=None,
        help=(
            "Adapter table to read: 'axiell' (the live system, the default) or "
            "'axiell_uat' (always synced to the test environment)."
        ),
    )
    parser.add_argument(
        "--folio-target",
        choices=["prod", "test", "dev"],
        default=None,
        help=(
            "FOLIO instance to target: 'prod' (EBSCO SaaS), 'test' (the EBSCO "
            "test environment) or 'dev' (the folio-dev-server sandbox). Defaults "
            "to the FOLIO_TARGET env var, then 'test'."
        ),
    )
    args = parser.parse_args()

    event = AxiellFolioSyncEvent(
        job_id=args.job_id,
        changeset_ids=args.changeset_ids or [],
        sample_limit=None if args.changeset_ids else args.sample_limit,
        dry_run=not args.live,
        hard_delete=args.hard_delete,
        folio_target=args.folio_target,
        transformer_type=args.source,
    )
    response = handler(
        event,
        use_rest_api_table=args.use_rest_api_table,
    )
    print(json.dumps(response.model_dump(mode="json"), indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run the Axiell to Folio sync step")
    parser.add_argument(
        "--use-cli",
        action="store_true",
        help="Invoke the local CLI handler instead of the ECS handler.",
    )
    cli_args, _ = parser.parse_known_args()

    if cli_args.use_cli:
        local_handler(parser)
    else:
        ecs_handler(
            arg_parser=parser,
            handler=ecs_task_handler,
            event_validator=event_validator,
            pipeline_step=PIPELINE_STEP,
        )
