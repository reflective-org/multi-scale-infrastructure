"""Regressions for the independent review of the dev-box service."""

import json
import urllib.error

from test_moves import click_move, finish_snapshot_and_restore, offered

from devbox import ingress, slack
from devbox.ec2ops import LaunchError
from devbox.worker import dispatch

from conftest import ALICE, command, ec2_event
from helpers import tick, to_ready, up


def test_first_up_with_a_slow_new_volume_explains_and_frees_the_session(world):
    w = world
    w.ec2.volume_never_available = True
    item = up(w)
    assert item["state"] == "idle" and item["home_volume_id"]  # recorded for next time
    assert "still being created" in w.slack.last_text()
    w.ec2.volume_never_available = False
    w.ec2.volumes[item["home_volume_id"]]["State"] = "available"
    assert up(w)["state"] == "launching"
    assert len(w.ec2.calls_of("create_home_volume")) == 1


def test_down_during_post_move_launch_still_retires_the_restored_copy(world, monkeypatch):
    w = world
    home = offered(w)["home_volume_id"]
    click_move(w)
    item = w.sessions.get("alice")
    w.ec2.snapshots[item["move_snapshot_id"]]["State"] = "completed"
    tick(w)
    restored = w.sessions.get("alice")["move_volume_id"]
    w.ec2.volumes[restored]["State"] = "available"

    def down_then_fail(**kw):
        dispatch(w.ctx, command("alice", "down"))
        raise LaunchError("ice", "InsufficientInstanceCapacity")

    monkeypatch.setattr(w.ec2, "run_instance", down_then_fail)
    tick(w)  # launches in the target zone; /gpu down lands mid-flight
    w.clock.advance(minutes=11)
    tick(w)
    after = w.sessions.get("alice")
    assert after["state"] == "idle" and after["home_volume_id"] == home
    assert w.ec2.tag(restored)["devbox:home"] == "superseded"


def test_unreferenced_restored_copy_is_swept(world):
    w = world
    stray = w.ec2.add_volume("alice", "us-east-2a", home="pending")
    w.clock.advance(hours=2)
    tick(w)
    assert w.ec2.tag(stray)["devbox:home"] == "pending"
    w.clock.advance(hours=2)
    tick(w)
    assert w.ec2.tag(stray)["devbox:home"] == "superseded"


def test_restored_copy_in_use_by_a_launch_is_not_swept(world):
    w = world
    offered(w)
    click_move(w)
    item = finish_snapshot_and_restore(w)
    w.clock.advance(hours=4)
    w.ec2.set_state(item["instance_id"], "running")
    tick(w)
    assert w.ec2.tag(item["launch_volume_id"])["devbox:home"] == "pending"


def test_failed_nudge_is_not_recorded_so_the_box_is_not_terminated_unwarned(world):
    w = world
    item = to_ready(w)
    w.clock.advance(minutes=61)
    w.metrics.set_activity(item["instance_id"], w.clock(), 61)
    w.slack.failing = True
    tick(w)
    assert "nudged_at" not in w.sessions.get("alice")
    w.clock.advance(minutes=40)
    w.metrics.set_activity(item["instance_id"], w.clock(), 101)
    tick(w)
    assert w.sessions.get("alice")["state"] == "ready"
    w.slack.failing = False
    tick(w)
    assert "nudged_at" in w.sessions.get("alice")


def test_failed_retag_after_a_move_is_retried_by_the_tick(world):
    w = world
    old_home = offered(w)["home_volume_id"]
    click_move(w)
    item = finish_snapshot_and_restore(w)
    w.ec2.set_state(item["instance_id"], "running")
    dispatch(w.ctx, ec2_event(item["instance_id"], "running"))
    w.metrics.booted.add(item["instance_id"])
    w.ec2.mark_home_error = RuntimeError("throttled")
    tick(w)
    after = w.sessions.get("alice")
    assert after["state"] == "ready" and after["retire_volume_id"] == old_home
    assert any("is ready" in t for t in w.slack.dms_to(ALICE.slack_user_id))
    w.ec2.mark_home_error = None
    w.metrics.set_activity(item["instance_id"], w.clock(), 30, gpu=90)
    tick(w)
    assert "retire_volume_id" not in w.sessions.get("alice")
    assert w.ec2.tag(item["launch_volume_id"])["devbox:home"] == "true"
    assert w.ec2.tag(old_home)["devbox:home"] == "superseded"


def test_slack_http_errors_never_raise():
    def boom(url, payload, token=None):
        raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, None)

    class Secrets:
        def get_secret_value(self, SecretId):
            return {"SecretString": json.dumps({"bot_token": "test-bot-token"})}

    client = slack.SlackClient(slack.SecretCache(Secrets(), "arn"), post=boom)
    assert client.dm("UALICE", "hi") is False
    client.respond("https://hooks.slack.com/x", "hi")  # logs, doesn't raise


def test_ingress_misconfiguration_is_not_a_5xx(monkeypatch):
    monkeypatch.setattr(ingress, "_deps", None)
    monkeypatch.setattr(ingress, "_default_deps", lambda: (_ for _ in ()).throw(KeyError("SIZES")))
    resp = ingress.handler({"headers": {}, "body": ""})
    assert resp["statusCode"] == 200
