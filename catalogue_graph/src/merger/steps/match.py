"""Finds the components that changed since the last run and splits them into groups."""

import typing

import polars as pl
import structlog
from pyiceberg.exceptions import NoSuchTableError

from id_minter.iceberg import WORKS_IDENTIFIED_TABLE
from merger.components import (
    COMPONENTS_SCHEMA,
    assign_groups,
    find_changed_components,
    read_previous_components,
)
from merger.matcher import load_works, match_works
from merger.models.step_events import MatchEvent, MatchResult
from utils.aws import df_to_s3_parquet
from utils.logger import ExecutionContext, get_trace_id, setup_logging
from utils.steps import create_job_id

logger = structlog.get_logger(__name__)


def handler(
    event: MatchEvent,
    execution_context: ExecutionContext | None = None,
    use_rest_api_table: bool = True,
) -> MatchResult:
    setup_logging(execution_context)

    previous = read_previous_components(event.baseline_s3_uri)

    # A new pipeline has no table, then a table with no snapshot, until the id
    # minter first writes.
    try:
        table = WORKS_IDENTIFIED_TABLE.get_table(use_rest_api_table)
    except NoSuchTableError:
        # Matching nothing here would empty the baseline of a pipeline that has one.
        if not previous.is_empty():
            raise
        table = None
    snapshot = table.current_snapshot() if table else None
    snapshot_id = event.iceberg_snapshot_id or (
        snapshot.snapshot_id if snapshot else None
    )

    if table is None or snapshot_id is None:
        logger.info("The works identified table is empty")
        work_count = 0
        current = pl.DataFrame(schema=COMPONENTS_SCHEMA)
    else:
        works = load_works(table, snapshot_id)
        work_count = works.height
        current = match_works(works)
    changed = assign_groups(find_changed_components(current, previous))

    changed_components_s3_uri = event.get_s3_uri("changed_components")
    df_to_s3_parquet(changed, changed_components_s3_uri)
    # The commit step replaces the baseline with these once every group is merged.
    df_to_s3_parquet(current, event.get_s3_uri("components"))

    result = MatchResult(
        job_id=event.job_id,
        iceberg_snapshot_id=snapshot_id,
        work_count=work_count,
        changed_work_count=changed.height,
        changed_component_count=changed["component_id"].n_unique(),
        group_count=changed["group"].n_unique(),
        changed_components_s3_uri=changed_components_s3_uri,
    )
    logger.info("Matched components", **result.model_dump())
    return result


def lambda_handler(event: dict, context: typing.Any) -> dict:
    execution_context = ExecutionContext(
        trace_id=get_trace_id(context),
        pipeline_step="batch_merger_match",
    )
    if "job_id" not in event:
        event["job_id"] = create_job_id(include_seconds=True)

    return handler(MatchEvent.model_validate(event), execution_context).model_dump(
        mode="json"
    )
