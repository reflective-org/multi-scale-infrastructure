import hashlib
import hmac
import json

from devbox import slack

from conftest import T0

SECRET = "8f742231b10e8888abcd99yyyzzz85a5"


def sign(body: bytes, ts: int, secret: str = SECRET) -> dict:
    sig = "v0=" + hmac.new(secret.encode(), b"v0:" + str(ts).encode() + b":" + body, hashlib.sha256).hexdigest()
    return {"x-slack-request-timestamp": str(ts), "x-slack-signature": sig}


def test_valid_signature_verifies():
    body = b"token=x&team_id=T0TEAM&text=up"
    assert slack.verify(SECRET, sign(body, int(T0)), body, T0)


def test_tampered_body_fails():
    body = b"text=up"
    assert not slack.verify(SECRET, sign(body, int(T0)), b"text=down", T0)


def test_wrong_secret_fails():
    body = b"text=up"
    assert not slack.verify(SECRET, sign(body, int(T0), secret="other"), body, T0)


def test_replay_window_is_300_seconds():
    body = b"text=up"
    assert slack.verify(SECRET, sign(body, int(T0) - 299), body, T0)
    assert not slack.verify(SECRET, sign(body, int(T0) - 301), body, T0)
    assert not slack.verify(SECRET, sign(body, int(T0) + 301), body, T0)


def test_missing_or_garbage_headers_fail():
    assert not slack.verify(SECRET, {}, b"x", T0)
    assert not slack.verify(SECRET, {"x-slack-request-timestamp": "soon", "x-slack-signature": "v0=00"}, b"x", T0)
    assert not slack.verify("", sign(b"x", int(T0)), b"x", T0)


def test_lower_headers():
    assert slack.lower_headers({"X-Slack-Signature": "a"}) == {"x-slack-signature": "a"}
    assert slack.lower_headers(None) == {}


class FakeSecrets:
    def __init__(self):
        self.calls = 0
        self.value = {"signing_secret": "one", "bot_token": "test-bot-token"}

    def get_secret_value(self, SecretId):
        self.calls += 1
        return {"SecretString": json.dumps(self.value)}


def test_secret_fetched_once_and_refetch_throttled():
    now = [T0]
    src = FakeSecrets()
    cache = slack.SecretCache(src, "arn", now=lambda: now[0])
    assert cache.get()["signing_secret"] == "one"
    cache.get()
    assert src.calls == 1
    # A forged request immediately after load can't force a re-fetch.
    assert cache.refresh() is False
    assert src.calls == 1
    now[0] += 61
    src.value = {"signing_secret": "two"}
    assert cache.refresh() is True
    assert cache.get()["signing_secret"] == "two"
    assert cache.refresh() is False


def test_respond_refuses_unexpected_hosts():
    posted = []
    client = slack.SlackClient(
        slack.SecretCache(FakeSecrets(), "arn"), post=lambda url, payload, token=None: posted.append(url) or {"ok": True}
    )
    client.respond("https://evil.example.com/x", "hi")
    client.respond("https://hooks.slack.com/commands/T/1/x", "hi")
    assert posted == ["https://hooks.slack.com/commands/T/1/x"]


def test_dm_uses_bot_token_and_user_channel():
    seen = []
    client = slack.SlackClient(
        slack.SecretCache(FakeSecrets(), "arn"),
        post=lambda url, payload, token=None: seen.append((url, payload, token)) or {"ok": True},
    )
    client.dm("UALICE", "ready")
    assert seen == [("https://slack.com/api/chat.postMessage", {"channel": "UALICE", "text": "ready"}, "test-bot-token")]
