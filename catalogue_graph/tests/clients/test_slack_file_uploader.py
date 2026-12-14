"""The Slack file uploader's own client handling."""

from __future__ import annotations

import httpx

from clients.slack_file_uploader import TIMEOUT_SECONDS, SlackFile, SlackFileUploader


def _slack(request: httpx.Request) -> httpx.Response:
    """Accepts every upload: one upload URL, the bytes, then the completion."""
    if request.url.path.endswith("files.getUploadURLExternal"):
        return httpx.Response(
            200,
            json={
                "ok": True,
                "upload_url": "https://files.example/u1",
                "file_id": "F1",
            },
        )
    return httpx.Response(200, json={"ok": True})


def _client() -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(_slack))


def test_slack_uploader_closes_the_client_it_made_but_not_one_passed_in() -> None:
    passed_in = _client()

    SlackFileUploader("xoxb-test", passed_in).upload(
        "C0TEST", [SlackFile("a.csv", b"x")]
    )
    owned = SlackFileUploader("xoxb-test")
    owned.http = _client()
    owned.upload("C0TEST", [SlackFile("a.csv", b"x")])

    assert not passed_in.is_closed
    assert owned.http.is_closed


def test_slack_uploader_bounds_each_request() -> None:
    uploader = SlackFileUploader("xoxb-test")

    assert uploader.http.timeout.read == TIMEOUT_SECONDS == 10
    uploader.http.close()
