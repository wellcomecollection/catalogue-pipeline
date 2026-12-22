from __future__ import annotations

import json
import os
import sys
import threading
import time
from argparse import ArgumentParser
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Concatenate, ParamSpec, Protocol, TypeVar

import boto3
import structlog
from botocore.exceptions import ClientError
from pydantic import BaseModel

from utils.logger import ExecutionContext, get_trace_id

logger = structlog.get_logger(__name__)

Params = ParamSpec("Params")
EventModel = TypeVar("EventModel", bound=BaseModel)
ResultModel = TypeVar("ResultModel", bound=BaseModel)
HandlerFunction = Callable[Concatenate[EventModel, Params], ResultModel | None]
EventValidator = Callable[[str], EventModel]

# Well under HeartbeatSeconds on the waitForTaskToken states.
HEARTBEAT_INTERVAL_SECONDS = 60

# Bound the wait for a heartbeat call already in flight.
HEARTBEAT_JOIN_TIMEOUT_SECONDS = 5

# Longer than the largest HeartbeatSeconds (20 minutes on the EC2 capacity provider,
# pipeline/terraform/modules/task_token_timing), so a persistent fault such as a missing
# IAM permission only ends the task once Step Functions must have stopped waiting.
MAX_HEARTBEAT_GAP_SECONDS = 25 * 60

# Step Functions has stopped waiting for this task, so retrying cannot help.
ABANDONED_TASK_ERROR_CODES = {"TaskTimedOut", "TaskDoesNotExist", "InvalidToken"}


def _exit_abandoned_task(reason: str) -> None:
    # Step Functions retries a timed-out step with a new task and never stops this
    # one, and raising here would only end the heartbeat thread, so end the process.
    try:
        logger.error(
            "Ending ECS task: Step Functions is no longer waiting", reason=reason
        )
        sys.stdout.flush()
        sys.stderr.flush()
    finally:
        os._exit(1)


class StepFunctionClient(Protocol):
    def send_task_success(self, taskToken: str, output: str) -> None: ...

    def send_task_failure(self, taskToken: str, error: str, cause: str) -> None: ...

    def send_task_heartbeat(self, taskToken: str) -> None: ...


class StepFunctionOutput:
    def __init__(
        self, task_token: str | None, stepfunctions_client: StepFunctionClient | None
    ) -> None:
        self.task_token = task_token
        self.stepfunctions_client = stepfunctions_client

    def _dump_result(self, result: ResultModel | None) -> str:
        if result is not None:
            return result.model_dump_json()
        return "{}"

    def send_success(self, result: ResultModel | None) -> None:
        output = self._dump_result(result)

        if self.stepfunctions_client is not None and self.task_token is not None:
            logger.info("Sending task success to Step Functions")
            self.stepfunctions_client.send_task_success(
                taskToken=self.task_token,
                output=output,
            )
        else:
            logger.info("Task result", output=output)

    def send_failure(self, error: Exception) -> None:
        error_output = json.dumps(
            {
                "message": str(error),
                "type": type(error).__name__,
                "stack": str(error.__traceback__),
            }
        )

        if self.stepfunctions_client is not None and self.task_token is not None:
            logger.error(
                "Sending task failure to Step Functions", error_output=error_output
            )
            # Step Functions matches Retry/Catch on this name, so send the real
            # exception type. Class names cannot contain a dot, so they can never
            # collide with the Lambda./ECS./States. prefixes already matched on.
            self.stepfunctions_client.send_task_failure(
                taskToken=self.task_token,
                error=type(error).__name__,
                cause=error_output,
            )
        else:
            logger.error("Task error", error_output=error_output)


@contextmanager
def task_heartbeat(
    stepfunctions_client: StepFunctionClient | None,
    task_token: str | None,
    interval_seconds: float = HEARTBEAT_INTERVAL_SECONDS,
    max_gap_seconds: float = MAX_HEARTBEAT_GAP_SECONDS,
) -> Iterator[None]:
    """Report liveness to Step Functions while the wrapped block runs.

    Without it a task that dies before calling SendTaskSuccess/SendTaskFailure looks
    the same as one still working, and the calling state hangs until `TimeoutSeconds`.
    """
    if stepfunctions_client is None or task_token is None:
        yield
        return

    stop = threading.Event()

    def beat() -> None:
        # Beat immediately: HeartbeatSeconds counts from state entry, so provisioning,
        # image pull and startup have already eaten into the budget by now.
        failures = 0
        last_beat = time.monotonic()
        while True:
            try:
                stepfunctions_client.send_task_heartbeat(taskToken=task_token)
                failures = 0
                last_beat = time.monotonic()
            except Exception as exc:
                if stop.is_set():
                    return
                code = (
                    exc.response.get("Error", {}).get("Code")
                    if isinstance(exc, ClientError)
                    else None
                )
                if code in ABANDONED_TASK_ERROR_CODES:
                    _exit_abandoned_task(str(code))
                    return
                failures += 1
                logger.warning("Failed to send task heartbeat", attempt=failures)
                if time.monotonic() - last_beat > max_gap_seconds:
                    _exit_abandoned_task("no heartbeat accepted within the gap limit")
                    return
            if stop.wait(interval_seconds):
                return

    thread = threading.Thread(target=beat, name="task-heartbeat", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=HEARTBEAT_JOIN_TIMEOUT_SECONDS)


def ecs_handler[EventModel: BaseModel, ResultModel: BaseModel, **Params](
    arg_parser: ArgumentParser,
    handler: Callable[
        Concatenate[EventModel, ExecutionContext, Params], ResultModel | None
    ],
    event_validator: Callable[[str], EventModel],
    pipeline_step: str,
    *handler_args: Params.args,
    **handler_kwargs: Params.kwargs,
) -> None:
    arg_parser.add_argument(
        "--event",
        type=str,
        help="Raw event in JSON format.",
        required=True,
    )
    arg_parser.add_argument(
        "--task-token",
        type=str,
        help="The Step Functions task token for reporting success or failure.",
        required=False,
    )

    ecs_args = arg_parser.parse_args()
    task_token = ecs_args.task_token

    stepfunctions_client = boto3.client("stepfunctions") if task_token else None
    step_output = StepFunctionOutput(task_token, stepfunctions_client)

    try:
        execution_context = ExecutionContext(
            trace_id=get_trace_id(),
            pipeline_step=pipeline_step,
        )
        event = event_validator(ecs_args.event)
        with task_heartbeat(stepfunctions_client, task_token):
            result = handler(
                event,
                execution_context,
                *handler_args,  # noqa: B026
                **handler_kwargs,
            )
        step_output.send_success(result)
        logger.info(
            "ECS task completed successfully",
            pipeline_step=pipeline_step,
        )
    except Exception as exc:
        step_output.send_failure(exc)
        raise


def create_job_id(include_seconds: bool = False) -> str:
    """Generate a job_id based on the current time using an iso8601 format like 20210701T1300,
    or 20210701T130005 with seconds, so runs that start in the same minute get their own ids."""
    return datetime.now().strftime(
        "%Y%m%dT%H%M%S" if include_seconds else "%Y%m%dT%H%M"
    )
