"""Shared fixtures for the failure reporting tests: failed records, a run report,
and fakes for S3, SNS and Slack."""

from __future__ import annotations

import csv
import io
import json
from typing import Any

import httpx

from adapters.steps.axiell_folio_sync.failure_notifier import SlackUpload
from adapters.steps.axiell_folio_sync.models import (
    FolioTarget,
    SyncErrorEntry,
    SyncSource,
)
from adapters.steps.axiell_folio_sync.report import AxiellFolioSyncReport

MANIFEST_BUCKET = "wellcomecollection-axiell-folio-sync-manifests"


def error_entry(
    record: int, reason: str | None, number: str | None = None
) -> SyncErrorEntry:
    """A mapping failure for collect:<record>, with an optional object number."""
    return SyncErrorEntry(
        source_id=f"collect:{record}",
        changeset_id="cs1",
        stage="mapping",
        error="detail",
        timestamp="2026-12-07T10:00:00+00:00",
        reason=reason,
        record_id=f"collect:{record}",
        object_number=number,
    )


def sync_report(
    errors: list[SyncErrorEntry],
    *,
    dry_run: bool = False,
    source: SyncSource = "axiell_uat",
    folio_target: FolioTarget = "test",
) -> AxiellFolioSyncReport:
    """A UAT run to FOLIO test, job 20261207T1000, with these failures."""
    return AxiellFolioSyncReport(
        job_id="20261207T1000",
        source=source,
        changeset_ids=["cs1"],
        dry_run=dry_run,
        folio_target=folio_target,
        counts={},
        errors=errors,
        s3_bucket=MANIFEST_BUCKET,
    )


def csv_rows(body: bytes) -> list[list[str]]:
    """The rows of a CSV of failures, header first."""
    return list(csv.reader(io.StringIO(body.decode("utf-8-sig"))))


class FakeS3:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.objects: dict[str, dict[str, Any]] = {}

    def put_object(self, **kwargs: Any) -> dict[str, Any]:
        if self.fail:
            raise RuntimeError("S3 unavailable")
        self.objects[kwargs["Key"]] = kwargs
        return {}


class FakeSns:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.published: list[dict[str, Any]] = []

    def publish(self, **kwargs: Any) -> dict[str, Any]:
        if self.fail:
            raise RuntimeError("SNS unavailable")
        self.published.append(kwargs)
        return {"MessageId": "m1", "ResponseMetadata": {"HTTPStatusCode": 200}}

    def content(self) -> dict[str, Any]:
        """The Chatbot content of the one message published."""
        [published] = self.published
        content: dict[str, Any] = json.loads(
            json.loads(published["Message"])["default"]
        )["content"]
        return content


class FakeSlack:
    """Slack's upload calls, recorded, over an httpx mock transport.

    Each upload URL request gets the next file id, F1, F2 and so on.
    """

    def __init__(self, fail_with: str | None = None) -> None:
        self.fail_with = fail_with
        self.requests: list[httpx.Request] = []
        self.tickets = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path.endswith("files.getUploadURLExternal"):
            self.tickets += 1
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "upload_url": f"https://files.example/u{self.tickets}",
                    "file_id": f"F{self.tickets}",
                },
            )
        if path.startswith("/u"):
            return httpx.Response(200, text="OK")
        if self.fail_with:
            return httpx.Response(200, json={"ok": False, "error": self.fail_with})
        return httpx.Response(200, json={"ok": True, "files": [{"id": "F1"}]})

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handler))


def slack_upload(slack: FakeSlack, token: str | None = "xoxb-test") -> SlackUpload:
    """An upload to channel C0TEST through the fake, with this token."""
    return SlackUpload("C0TEST", lambda: token, http_client=slack.client())
