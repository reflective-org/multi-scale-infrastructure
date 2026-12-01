import base64
import hashlib
import hmac
import json
import urllib.parse

import pytest

from devbox import ingress, slack

from conftest import ADMIN, ALICE, BOB, T0, FakeRegistry, make_config

SECRET = "signing-secret-for-tests"


class Secrets:
    def __init__(self, value=SECRET, fail=False):
        self.value = value
        self.fail = fail
        self.calls = 0

    def get_secret_value(self, SecretId):
        self.calls += 1
        if self.fail:
            raise RuntimeError("AccessDenied")
        return {"SecretString": json.dumps({"signing_secret": self.value, "bot_token": "test-bot-token"})}


class Lambda:
    def __init__(self):
        self.invokes = []

    def invoke(self, **kw):
        self.invokes.append(json.loads(kw["Payload"]))
        assert kw["InvocationType"] == "Event"
        assert kw["FunctionName"] == "multi-scale-devbox-worker"


@pytest.fixture
def env():
    now = [T0]
    secrets = Secrets()
    lam = Lambda()
    deps = ingress.Deps(
        cfg=make_config(),
        secrets=slack.SecretCache(secrets, "arn", now=lambda: now[0]),
        registry=FakeRegistry([ALICE, BOB, ADMIN]),  # type: ignore[arg-type]
        lambda_client=lam,
        now=lambda: now[0],
    )
    return deps, lam, secrets, now


def form(**fields) -> bytes:
    base = {
        "team_id": "T0TEAM",
        "api_app_id": "A0APP",
        "user_id": ALICE.slack_user_id,
        "command": "/gpu",
        "text": "",
        "response_url": "https://hooks.slack.com/commands/T/1/x",
    }
    base.update(fields)
    return urllib.parse.urlencode(base).encode()


def event(body: bytes, ts=None, secret=SECRET, b64=False, header_case=str.title, extra=None) -> dict:
    ts = int(T0) if ts is None else ts
    sig = "v0=" + hmac.new(secret.encode(), b"v0:" + str(ts).encode() + b":" + body, hashlib.sha256).hexdigest()
    headers = {header_case("x-slack-request-timestamp"): str(ts), header_case("x-slack-signature"): sig, **(extra or {})}
    return {
        "headers": headers,
        "body": base64.b64encode(body).decode() if b64 else body.decode(),
        "isBase64Encoded": b64,
    }


def text_of(resp):
    return json.loads(resp["body"])["text"]


def test_valid_command_acks_and_invokes_worker_once(env):
    deps, lam, _, _ = env
    resp = ingress.handler(event(form(text="up small")), deps=deps)
    assert resp["statusCode"] == 200
    assert "Starting" in text_of(resp)
    assert lam.invokes == [
        {
            "kind": "command",
            "user": "alice",
            "command": {"name": "up", "size": "small"},
            "response_url": "https://hooks.slack.com/commands/T/1/x",
        }
    ]


def test_base64_body_is_decoded_before_verifying(env):
    deps, lam, _, _ = env
    resp = ingress.handler(event(form(text="status"), b64=True), deps=deps)
    assert resp["statusCode"] == 200
    assert lam.invokes[0]["command"] == {"name": "status"}


def test_mixed_case_headers_verify(env):
    deps, lam, _, _ = env
    ingress.handler(event(form(text="status"), header_case=str.upper), deps=deps)
    assert len(lam.invokes) == 1


def test_tampered_body_is_rejected_without_invoking(env):
    deps, lam, _, _ = env
    ev = event(form(text="status"))
    ev["body"] = form(text="down").decode()
    resp = ingress.handler(ev, deps=deps)
    assert resp["statusCode"] == 401
    assert lam.invokes == []


@pytest.mark.parametrize(("age", "ok"), [(299, True), (301, False)])
def test_timestamp_window(env, age, ok):
    deps, lam, _, _ = env
    resp = ingress.handler(event(form(text="status"), ts=int(T0) - age), deps=deps)
    assert (resp["statusCode"] == 200) is ok
    assert bool(lam.invokes) is ok


def test_slack_retries_are_acked_and_dropped(env):
    deps, lam, _, _ = env
    resp = ingress.handler(event(form(text="up"), extra={"X-Slack-Retry-Num": "1"}), deps=deps)
    assert resp["statusCode"] == 200
    assert lam.invokes == []


def test_unknown_user_is_told_and_nothing_runs(env):
    deps, lam, _, _ = env
    resp = ingress.handler(event(form(text="up", user_id="UNOBODY")), deps=deps)
    assert "not registered" in text_of(resp)
    assert lam.invokes == []


def test_other_workspace_or_app_is_refused(env):
    deps, lam, _, _ = env
    for f in (form(team_id="T0OTHER", text="up"), form(api_app_id="A0OTHER", text="up")):
        resp = ingress.handler(event(f), deps=deps)
        assert "isn't set up" in text_of(resp)
    assert lam.invokes == []


def test_help_is_answered_inline(env):
    deps, lam, _, _ = env
    resp = ingress.handler(event(form(text="help")), deps=deps)
    assert "/gpu up" in text_of(resp) and "`a100` (default)" in text_of(resp)
    assert lam.invokes == []


def test_usage_errors_are_answered_inline(env):
    deps, lam, _, _ = env
    resp = ingress.handler(event(form(text="up block")), deps=deps)
    assert "cr-" in text_of(resp)
    assert lam.invokes == []


def test_up_block_is_forwarded_with_the_reservation(env):
    deps, lam, _, _ = env
    ingress.handler(event(form(text="up block cr-0123456789abcdef0")), deps=deps)
    assert lam.invokes[0]["command"] == {"name": "up", "reservation_id": "cr-0123456789abcdef0"}


def test_non_admin_cannot_stop_someone_else(env):
    deps, lam, _, _ = env
    resp = ingress.handler(event(form(text="down <@UBOB|bob>")), deps=deps)
    assert "Only admins" in text_of(resp)
    assert lam.invokes == []


def test_admin_can_stop_someone_else(env):
    deps, lam, _, _ = env
    ingress.handler(event(form(text="down <@UBOB|bob>", user_id=ADMIN.slack_user_id)), deps=deps)
    assert lam.invokes[0]["target_user"] == "bob"
    assert lam.invokes[0]["user"] == ADMIN.username


def test_status_all_is_admin_only(env):
    deps, lam, _, _ = env
    resp = ingress.handler(event(form(text="status all")), deps=deps)
    assert "Only admins" in text_of(resp)
    ingress.handler(event(form(text="status all", user_id=ADMIN.slack_user_id)), deps=deps)
    assert lam.invokes[0]["command"] == {"name": "status_all"}


def test_secret_unavailable_is_a_clear_message(env):
    deps, lam, secrets, _ = env
    secrets.fail = True
    resp = ingress.handler(event(form(text="up")), deps=deps)
    assert resp["statusCode"] == 200
    assert "misconfigured" in text_of(resp)
    assert lam.invokes == []


def test_rotated_secret_is_picked_up_once_the_throttle_allows(env):
    deps, lam, secrets, now = env
    ingress.handler(event(form(text="status")), deps=deps)  # loads the old secret
    secrets.value = "rotated"
    now[0] += 120
    resp = ingress.handler(event(form(text="status"), ts=int(now[0]), secret="rotated"), deps=deps)
    assert resp["statusCode"] == 200
    assert len(lam.invokes) == 2


def test_forged_requests_dont_hammer_secrets_manager(env):
    deps, lam, secrets, _ = env
    ingress.handler(event(form(text="status")), deps=deps)
    for _ in range(20):
        ingress.handler(event(form(text="status"), secret="forged"), deps=deps)
    assert secrets.calls == 1
    assert len(lam.invokes) == 1  # only the genuine request reached the worker


def test_button_click_is_forwarded(env):
    deps, lam, _, _ = env
    payload = {
        "type": "block_actions",
        "team": {"id": "T0TEAM"},
        "api_app_id": "A0APP",
        "user": {"id": ALICE.slack_user_id},
        "response_url": "https://hooks.slack.com/actions/T/1/y",
        "actions": [{"action_id": "snooze", "value": json.dumps({"owner": "alice", "session": "s1"})}],
    }
    body = urllib.parse.urlencode({"payload": json.dumps(payload)}).encode()
    resp = ingress.handler(event(body), deps=deps)
    assert resp["statusCode"] == 200
    assert lam.invokes == [
        {
            "kind": "action",
            "user": "alice",
            "action": "snooze",
            "value": {"owner": "alice", "session": "s1"},
            "response_url": "https://hooks.slack.com/actions/T/1/y",
        }
    ]


def test_unexpected_errors_never_become_5xx(env):
    deps, lam, _, _ = env

    def boom(**kw):
        raise RuntimeError("throttled")

    lam.invoke = boom
    resp = ingress.handler(event(form(text="up")), deps=deps)
    assert resp["statusCode"] == 200
    assert "went wrong" in text_of(resp)
