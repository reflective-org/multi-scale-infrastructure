"""Slack request verification, credentials, and outbound messages.

Verification follows Slack's v0 scheme: HMAC-SHA256 over
``v0:{timestamp}:{raw body}`` with the app's signing secret, compared in
constant time, rejecting timestamps more than five minutes from now.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import urllib.request
from collections.abc import Callable

REPLAY_WINDOW_S = 300
SECRET_REFETCH_MIN_S = 60
SLACK_API = "https://slack.com/api/"


def lower_headers(headers: dict[str, str] | None) -> dict[str, str]:
    return {k.lower(): v for k, v in (headers or {}).items()}


def verify(signing_secret: str, headers: dict[str, str], body: bytes, now: float) -> bool:
    """True if ``body`` was signed by Slack with ``signing_secret``.

    ``headers`` must already be lower-cased (see ``lower_headers``).
    """
    timestamp = headers.get("x-slack-request-timestamp", "")
    signature = headers.get("x-slack-signature", "")
    if not timestamp or not signature or not signing_secret:
        return False
    try:
        ts = int(timestamp)
    except ValueError:
        return False
    if abs(now - ts) > REPLAY_WINDOW_S:
        return False
    base = b"v0:" + timestamp.encode() + b":" + body
    expected = "v0=" + hmac.new(signing_secret.encode(), base, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


class SecretCache:
    """The app's Slack credentials, fetched once per container.

    ``refresh`` re-fetches (to pick up a rotated secret) at most once a minute,
    so a flood of forged requests can't become a flood of Secrets Manager calls.
    """

    def __init__(self, client, arn: str, now: Callable[[], float] = time.time):
        self._client = client
        self._arn = arn
        self._now = now
        self._value: dict | None = None
        self._fetched_at = float("-inf")

    def get(self) -> dict:
        if self._value is None:
            self._fetch()
        return self._value  # type: ignore[return-value]

    def refresh(self) -> bool:
        """Re-fetch if allowed; True if a fresh value was loaded."""
        if self._now() - self._fetched_at < SECRET_REFETCH_MIN_S:
            return False
        self._fetch()
        return True

    def _fetch(self) -> None:
        self._fetched_at = self._now()
        raw = self._client.get_secret_value(SecretId=self._arn)["SecretString"]
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("Slack secret must be a JSON object")
        self._value = value


def _post_json(url: str, payload: dict, token: str | None = None, timeout: float = 10) -> dict:
    data = json.dumps(payload).encode()
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read().decode() or "{}"
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        return {"ok": body.strip() == "ok"}


class SlackClient:
    """Outbound messages. Never logs response URLs: they are bearer links."""

    def __init__(self, secrets: SecretCache, post: Callable[..., dict] = _post_json):
        self._secrets = secrets
        self._post = post

    def dm(self, slack_user_id: str, text: str, blocks: list | None = None) -> bool:
        """True if Slack accepted the message. Never raises."""
        payload: dict = {"channel": slack_user_id, "text": text}
        if blocks:
            payload["blocks"] = blocks
        try:
            token = self._secrets.get().get("bot_token", "")
            result = self._post(SLACK_API + "chat.postMessage", payload, token=token)
        except Exception as exc:  # HTTP 429/5xx, timeouts, secret unavailable
            print(json.dumps({"slack_error": type(exc).__name__, "method": "chat.postMessage"}))
            return False
        if not result.get("ok"):
            print(json.dumps({"slack_error": result.get("error", "unknown"), "method": "chat.postMessage"}))
            return False
        return True

    def respond(
        self,
        response_url: str,
        text: str,
        blocks: list | None = None,
        replace_original: bool = False,
    ) -> None:
        if not response_url.startswith("https://hooks.slack.com/"):
            print(json.dumps({"slack_error": "unexpected response_url host"}))
            return
        payload: dict = {"response_type": "ephemeral", "text": text, "replace_original": replace_original}
        if blocks:
            payload["blocks"] = blocks
        try:
            self._post(response_url, payload)
        except Exception as exc:
            print(json.dumps({"slack_error": type(exc).__name__, "method": "response_url"}))
