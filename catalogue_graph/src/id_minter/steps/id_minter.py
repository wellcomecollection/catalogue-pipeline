#!/usr/bin/env python
"""ID Minter step — Lambda and CLI entry points.

Follows the runtime / handler pattern used by the EBSCO adapter loader.
"""

from __future__ import annotations

import argparse
from typing import Any, Literal

import structlog
from pydantic import BaseModel, ConfigDict
from pyiceberg.table import Table as IcebergTable

from core.sinks import IcebergSink
from core.transformer import SinkResult
from id_minter.config import ID_MINTER_CONFIG, IdMinterConfig
from id_minter.database import apply_migrations
from id_minter.iceberg import WORKS_IDENTIFIED_TABLE
from id_minter.id_minting_source import IdMintingSource
from id_minter.id_minting_transformer import IdMintingTransformer
from id_minter.models.identifier import IdResolver
from id_minter.models.step_events import (
    StepFunctionMintingRequest,
)
from id_minter.reporting import IdMinterReport
from id_minter.resolvers.data_api_resolver import DataApiIdResolver
from id_minter.resolvers.minting_resolver import MintingResolver
from id_minter.schemata import works_identified_row
from models.incremental_window import IncrementalWindow
from utils.aws import pydantic_from_s3_json
from utils.elasticsearch import ElasticsearchMode, get_client
from utils.logger import ExecutionContext, get_trace_id, setup_logging
from utils.steps import create_job_id

logger = structlog.get_logger(__name__)


class IdMinterRuntime(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    config: IdMinterConfig = ID_MINTER_CONFIG
    resolver: IdResolver
    source_es_mode: ElasticsearchMode = "private"
    # None only on a dry run, which writes nothing
    iceberg_table: IcebergTable | None = None


class IdMinterResult(BaseModel):
    """Run summary. Deliberately does not echo source_identifiers: a full
    partition's id list would blow the Step Functions 256 KB task-output limit."""

    job_id: str
    window: IncrementalWindow | None = None
    success_count: int
    failure_count: int
    report_s3_uri: str


def build_runtime(
    config_obj: IdMinterConfig | None = None,
    resolver: IdResolver | None = None,
    source_es_mode: ElasticsearchMode = "private",
    iceberg_table_mode: Literal["rest", "local"] = "rest",
    load_iceberg_table: bool = True,
) -> IdMinterRuntime:
    cfg = config_obj or ID_MINTER_CONFIG
    res = resolver or MintingResolver(cfg)
    iceberg_table = None
    if load_iceberg_table:
        iceberg_table = WORKS_IDENTIFIED_TABLE.get_table(
            use_rest_api_table=iceberg_table_mode == "rest",
            create_if_not_exists=True,
        )

    return IdMinterRuntime(
        config=cfg,
        resolver=res,
        source_es_mode=source_es_mode,
        iceberg_table=iceberg_table,
    )


def execute(
    request: StepFunctionMintingRequest,
    runtime: IdMinterRuntime,
) -> SinkResult:
    if runtime.iceberg_table is None:
        raise ValueError("The works_identified table is not loaded")

    if runtime.config.apply_migrations:
        logger.info("Applying database migrations")
        apply_migrations(runtime.config)

    logger.info(
        "Processing minting request",
        job_id=request.job_id,
        source_identifier_count=len(request.source_identifiers)
        if request.source_identifiers
        else None,
        window=request.window.model_dump() if request.window else None,
        source_index_prefix=runtime.config.source_index_prefix,
    )

    source_client = get_client(
        api_key_name="id_minter",
        pipeline_date=runtime.config.pipeline_date,
        es_mode=runtime.source_es_mode,
    )
    elastic_source = IdMintingSource(
        source_scope=request.source_scope,
        es_client=source_client,
        index_name=runtime.config.source_index_name,
    )
    transformer = IdMintingTransformer(elastic_source, resolver=runtime.resolver)

    # A failed Iceberg append raises and fails the partition.
    return transformer.stream_to(
        IcebergSink(runtime.iceberg_table, works_identified_row)
    )


def log_runtime_config(
    runtime: IdMinterRuntime,
    request: StepFunctionMintingRequest,
) -> None:
    cfg = runtime.config
    resolver_name = type(runtime.resolver).__name__
    db_host = (
        f"{cfg.rds_cluster_id} ({cfg.rds_region})"
        if isinstance(runtime.resolver, DataApiIdResolver)
        else f"{cfg.rds_client.primary_host}:{cfg.rds_client.port}"
    )
    source_date = cfg.source_index_date_suffix or cfg.pipeline_date
    date_info = cfg.pipeline_date
    if source_date != cfg.pipeline_date:
        date_info += f" (source: {source_date})"

    logger.info(
        "Runtime configuration",
        resolver=resolver_name,
        database=f"{cfg.db_name} @ {db_host}",
        pipeline_date=date_info,
        source_es=f"{runtime.source_es_mode} → {cfg.source_index_name}",
        iceberg_table=".".join(runtime.iceberg_table.name())
        if runtime.iceberg_table
        else "not loaded",
        mode=request.source_scope.mode_label,
        identifiers=request.source_identifiers,
        window=request.window.model_dump() if request.window else None,
        migrations="yes" if cfg.apply_migrations else "no",
    )


def handler(
    event: StepFunctionMintingRequest,
    runtime: IdMinterRuntime,
    execution_context: ExecutionContext | None = None,
) -> IdMinterResult:
    setup_logging(execution_context)
    log_runtime_config(runtime, event)
    result = execute(event, runtime=runtime)

    logger.info(
        "Minting complete",
        job_id=event.job_id,
        success_count=len(result.accepted_ids),
        failure_count=len(result.errors),
    )

    report = IdMinterReport(
        pipeline_date=runtime.config.pipeline_date,
        job_id=event.job_id,
        successful_ids=result.accepted_ids,
        errors=result.errors,
        s3_bucket=runtime.config.s3_bucket,
        s3_prefix=runtime.config.s3_prefix,
    )
    report.publish()

    return IdMinterResult.model_validate(
        {
            **event.model_dump(),
            "success_count": len(result.accepted_ids),
            "failure_count": len(result.errors),
            "report_s3_uri": report.s3_uri,
        }
    )


def lambda_handler(event: dict, context: Any) -> dict[str, Any]:
    execution_context = ExecutionContext(
        trace_id=get_trace_id(context),
        pipeline_step="id_minter",
    )
    if "s3_uri" in event:
        # A partition ref from the find-work step; resolve the full request
        # (ids + per-partition job_id) from S3.
        request = pydantic_from_s3_json(StepFunctionMintingRequest, event["s3_uri"])
    else:
        if "job_id" not in event:
            event["job_id"] = create_job_id()
        request = StepFunctionMintingRequest.model_validate(event)
        # Neither ids nor window means a full-index mint; require an explicit
        # opt-in so a mistyped invoke (e.g. "s3Uri") fails loudly instead.
        if (
            request.source_identifiers is None
            and request.window is None
            and event.get("full") is not True
        ):
            raise ValueError(
                "Neither source_identifiers nor window given; "
                "pass 'full': true to mint the entire index."
            )
    runtime = build_runtime()
    response = handler(
        request,
        runtime=runtime,
        execution_context=execution_context,
    )
    return response.model_dump(mode="json")


def local_handler(parser: argparse.ArgumentParser) -> None:
    # -- Source selection (mutually exclusive: ids, window, or neither for full) --
    parser.add_argument(
        "--source-identifiers",
        nargs="+",
        required=False,
        default=None,
        help="One or more source identifiers to mint (IDs mode).",
    )
    parser.add_argument(
        "--window-end",
        type=str,
        required=False,
        default=None,
        help="End of the time window (ISO 8601). Window mode.",
    )
    parser.add_argument(
        "--window-start",
        type=str,
        required=False,
        default=None,
        help="Start of the time window (ISO 8601). Defaults to end_time - 15 minutes.",
    )
    parser.add_argument(
        "--job-id",
        type=str,
        required=False,
        help="Optional job ID (defaults to current time if omitted).",
    )
    parser.add_argument(
        "--source-index-prefix",
        type=str,
        required=False,
        help="Override the upstream ES index name prefix.",
    )
    parser.add_argument(
        "--apply-migrations",
        action="store_true",
        default=False,
        help="Apply database migrations before running.",
    )
    parser.add_argument(
        "--resolver",
        choices=["local", "data-api"],
        default="data-api",
        help="ID resolver backend: 'local' (pymysql to local MySQL) "
        "or 'data-api' (AWS RDS Data API). Default: data-api.",
    )
    parser.add_argument(
        "--pipeline-date",
        type=str,
        required=False,
        help="Override the pipeline date (used for ES secrets and as default for the source index suffix).",
    )
    parser.add_argument(
        "--source-index-date-suffix",
        type=str,
        required=False,
        help="Override the date suffix for the source index. Defaults to --pipeline-date.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Print the resolved configuration and exit without running.",
    )
    parser.add_argument(
        "--source-es-mode",
        choices=["public", "private", "local"],
        default="public",
        help="Elasticsearch mode for reading source documents. Default: public.",
    )
    parser.add_argument(
        "--iceberg-table-mode",
        choices=["rest", "local"],
        default="local",
        help="Catalog of the works_identified Iceberg table: S3 Tables or the local one. Default: local.",
    )

    args = parser.parse_args()

    job_id = args.job_id or create_job_id()
    request = StepFunctionMintingRequest(
        source_identifiers=args.source_identifiers,
        window=IncrementalWindow.from_argparser(args),
        job_id=job_id,
    )

    overrides: dict = {}
    if args.source_index_prefix:
        overrides["source_index_prefix"] = args.source_index_prefix
    if args.apply_migrations:
        overrides["apply_migrations"] = True
    if args.pipeline_date:
        overrides["pipeline_date"] = args.pipeline_date
    if args.source_index_date_suffix:
        overrides["source_index_date_suffix"] = args.source_index_date_suffix

    config_obj = IdMinterConfig(**overrides) if overrides else None
    cfg = config_obj or ID_MINTER_CONFIG

    resolver: IdResolver
    if args.resolver == "data-api":
        resolver = DataApiIdResolver(cfg)
    else:
        resolver = MintingResolver(cfg)

    runtime = build_runtime(
        config_obj,
        resolver=resolver,
        source_es_mode=args.source_es_mode,
        iceberg_table_mode=args.iceberg_table_mode,
        load_iceberg_table=not args.dry_run,
    )

    if args.dry_run:
        log_runtime_config(runtime, request)
        return

    execution_context = ExecutionContext(
        trace_id=get_trace_id(),
        pipeline_step="id_minter",
    )

    response = handler(
        event=request,
        runtime=runtime,
        execution_context=execution_context,
    )
    logger.info(
        "ID minter run complete",
        response=response.model_dump(mode="json"),
    )


if __name__ == "__main__":
    local_handler(argparse.ArgumentParser(description="Run the id_minter locally."))
