"""Client for uploading a file to a Slack channel as a bot.

Chatbot can only post text, so a file such as a CSV needs a Slack app's bot
token with the ``files:write`` scope. Slack's upload asks for an upload URL for
each file and sends the bytes to it, then completes the upload of all of them
into a channel in one call, where the comment is posted as the message the
files are attached to.

See: https://api.slack.com/messaging/files#uploading_files
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

SLACK_API = "https://slack.com/api"
# Per request. The upload runs after the sync's writes, inside the Lambda's own
# timeout, so a slow Slack must not hold the run for long.
TIMEOUT_SECONDS = 10


class SlackError(RuntimeError):
    """A Slack API call failed, with the error code Slack returned."""


@dataclass(frozen=True)
class SlackFile:
    """One file to upload, with the title Slack shows for it."""

    filename: str
    content: bytes
    title: str | None = None


class SlackFileUploader:
    def __init__(self, token: str, http_client: httpx.Client | None = None) -> None:
        self.token = token
        # A client passed in belongs to the caller; one made here is closed
        # after each upload, so a warm Lambda does not keep its connections.
        self._owns_http = http_client is None
        self.http = http_client or httpx.Client(timeout=TIMEOUT_SECONDS)

    def _call(self, method: str, **kwargs: Any) -> dict[str, Any]:
        response = self.http.post(
            f"{SLACK_API}/{method}",
            headers={"Authorization": f"Bearer {self.token}"},
            **kwargs,
        )
        response.raise_for_status()
        body: dict[str, Any] = response.json()
        # Slack reports a failed call as HTTP 200 with ok false.
        if not body.get("ok"):
            raise SlackError(f"{method}: {body.get('error', 'unknown error')}")
        return body

    def upload(
        self,
        channel_id: str,
        files: list[SlackFile],
        *,
        comment: str | None = None,
    ) -> list[str]:
        """Upload the files into the channel as one message, returning their ids.

        The bot must have been invited to the channel. Nothing is posted unless
        every file uploads, since the completing call is what posts them.
        """
        try:
            return self._upload(channel_id, files, comment)
        finally:
            if self._owns_http:
                self.http.close()

    def _upload(
        self, channel_id: str, files: list[SlackFile], comment: str | None
    ) -> list[str]:
        uploaded = []
        for file in files:
            ticket = self._call(
                "files.getUploadURLExternal",
                data={"filename": file.filename, "length": str(len(file.content))},
            )
            sent = self.http.post(ticket["upload_url"], content=file.content)
            sent.raise_for_status()
            uploaded.append(
                {"id": ticket["file_id"], "title": file.title or file.filename}
            )

        completion: dict[str, Any] = {"files": uploaded, "channel_id": channel_id}
        if comment:
            completion["initial_comment"] = comment
        self._call("files.completeUploadExternal", json=completion)
        return [str(file["id"]) for file in uploaded]
