"""Stuck sessions, stray instances and leftover volumes (R10)."""

from devbox.state import ATTACHING, LAUNCHING
from devbox.worker import dispatch

from conftest import ADMIN, ALICE
from helpers import tick, to_ready, up


def test_stray_devbox_instance_is_terminated_and_reported(world):
    w = world
    stray = w.ec2.add_instance("mallory", launched_minutes_ago=30)
    tick(w)
    assert ("terminate", stray) in w.ec2.calls
    assert any(stray in t and "Owner=mallory" in t for t in w.slack.dms_to(ADMIN.slack_user_id))


def test_young_stray_is_left_alone(world):
    w = world
    young = w.ec2.add_instance("alice", launched_minutes_ago=2)
    tick(w)
    assert ("terminate", young) not in w.ec2.calls


def test_session_boxes_are_not_reaped(world):
    w = world
    item = to_ready(w)
    w.clock.advance(hours=1)
    w.metrics.set_activity(item["instance_id"], w.clock(), 60, gpu=90)
    tick(w)
    assert ("terminate", item["instance_id"]) not in w.ec2.calls


def test_stuck_attaching_is_terminated(world):
    w = world
    item = up(w)
    w.ec2.set_state(item["instance_id"], "running")
    w.sessions.transition("alice", from_states=[LAUNCHING], to_state=ATTACHING, now=w.clock())
    w.clock.advance(minutes=25)
    tick(w)
    assert w.sessions.get("alice")["state"] == "terminating"
    assert ("terminate", item["instance_id"]) in w.ec2.calls


def test_launch_that_never_recorded_an_instance_returns_to_idle(world):
    w = world
    w.sessions.transition("alice", from_states=["idle"], to_state=LAUNCHING, now=w.clock(), set={"session_id": "s1"})
    w.clock.advance(minutes=11)
    tick(w)
    assert w.sessions.get("alice")["state"] == "idle"
    assert any("never started" in t for t in w.slack.dms_to(ALICE.slack_user_id))


def test_terminating_box_that_wont_die_is_retried_and_reported_once(world):
    w = world
    item = to_ready(w)
    from conftest import command

    dispatch(w.ctx, command("alice", "down"))
    w.ec2.set_state(item["instance_id"], "running")  # terminate didn't take
    w.clock.advance(minutes=11)
    tick(w)
    w.ec2.set_state(item["instance_id"], "running")  # still won't die
    tick(w)
    assert len(w.ec2.calls_of("terminate")) == 3
    assert len([t for t in w.slack.dms_to(ADMIN.slack_user_id) if "still running" in t]) == 1


def test_superseded_volumes_deleted_after_retention(world):
    w = world
    old = w.ec2.add_volume("alice", "us-east-2b", home="superseded", **{"devbox:superseded-at": str(int(w.clock() - 15 * 86400))})
    recent = w.ec2.add_volume("alice", "us-east-2b", home="superseded", **{"devbox:superseded-at": str(int(w.clock() - 13 * 86400))})
    attached = w.ec2.add_volume(
        "alice", "us-east-2b", home="superseded", state="in-use", **{"devbox:superseded-at": str(int(w.clock() - 30 * 86400))}
    )
    tick(w)
    assert old not in w.ec2.volumes
    assert recent in w.ec2.volumes and attached in w.ec2.volumes


def test_move_snapshots_deleted_after_retention(world):
    w = world
    snap = w.ec2.create_move_snapshot("vol-x", "alice")
    w.clock.advance(days=13)
    tick(w)
    assert snap in w.ec2.snapshots
    w.clock.advance(days=2)
    tick(w)
    assert snap not in w.ec2.snapshots


def test_one_bad_row_does_not_stop_the_tick(world, monkeypatch):
    w = world
    stray = w.ec2.add_instance("mallory", launched_minutes_ago=30)
    w.sessions.transition("alice", from_states=["idle"], to_state="moving", now=w.clock(), set={"session_id": "s1"})  # no move fields
    tick(w)
    assert ("terminate", stray) in w.ec2.calls


def test_box_stuck_pending_is_terminated(world):
    w = world
    item = up(w)  # the fake leaves it pending; no running event ever comes
    w.clock.advance(minutes=26)
    tick(w)
    assert w.sessions.get("alice")["state"] == "terminating"
    assert ("terminate", item["instance_id"]) in w.ec2.calls
    assert any("still pending" in t for t in w.slack.dms_to(ADMIN.slack_user_id))


def test_launch_failure_after_down_does_not_crash(world, monkeypatch):
    from devbox.ec2ops import LaunchError

    w = world

    def down_then_fail(**kw):
        from conftest import command

        dispatch(w.ctx, command("alice", "down"))
        raise LaunchError("quota", "VcpuLimitExceeded")

    monkeypatch.setattr(w.ec2, "run_instance", down_then_fail)
    up(w)
    assert w.sessions.get("alice")["state"] == "terminating"
    assert not any("went wrong" in r[1] for r in w.slack.responses)
    tick(w)
    w.clock.advance(minutes=11)
    tick(w)
    assert w.sessions.get("alice")["state"] == "idle"
