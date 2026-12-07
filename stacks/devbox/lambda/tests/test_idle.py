"""Idle nudges, snoozes and the session time limit (AE5, R8, R9)."""

import json

from devbox.worker import dispatch

from conftest import ADMIN, ALICE, action
from helpers import tick, to_ready


def ready_idle_for(w, minutes=61, **activity):
    item = to_ready(w)
    w.clock.advance(minutes=minutes)
    w.metrics.set_activity(item["instance_id"], w.clock(), minutes, **activity)
    return item


def nudges(w):
    return [t for t in w.slack.dms_to(ALICE.slack_user_id) if "has been idle" in t]


def nudge_buttons(w):
    blocks = [b for s, t, b in w.slack.dms if s == ALICE.slack_user_id and b and "idle" in t][-1]
    return {e["action_id"]: json.loads(e["value"]) for e in blocks[1]["elements"]}


def test_ae5_idle_box_is_nudged_once(world):
    w = world
    ready_idle_for(w)
    tick(w)
    tick(w)
    assert len(nudges(w)) == 1
    assert "8×A100 40GB" in nudges(w)[0] and "$21.96/hour" in nudges(w)[0]
    assert set(nudge_buttons(w)) == {"snooze", "terminate_now"}


def test_not_nudged_before_the_idle_period(world):
    w = world
    ready_idle_for(w, minutes=30)
    tick(w)
    assert nudges(w) == []


def test_grace_elapsed_without_snooze_terminates(world):
    w = world
    item = ready_idle_for(w)
    tick(w)
    w.clock.advance(minutes=31)
    w.metrics.set_activity(item["instance_id"], w.clock(), 92)
    tick(w)
    assert w.sessions.get("alice")["state"] == "terminating"
    assert ("terminate", item["instance_id"]) in w.ec2.calls
    w.ec2.set_state(item["instance_id"], "terminated")
    tick(w)
    assert any("Your idle box was terminated" in t for t in w.slack.dms_to(ALICE.slack_user_id))


def test_snooze_defers_termination_until_it_expires(world):
    w = world
    item = ready_idle_for(w)
    tick(w)
    dispatch(w.ctx, action("alice", "snooze", nudge_buttons(w)["snooze"]))
    assert "Snoozed until" in w.slack.last_text() and "(1 of 3)" in w.slack.last_text()
    w.clock.advance(minutes=119)
    w.metrics.set_activity(item["instance_id"], w.clock(), 180)
    tick(w)
    assert w.sessions.get("alice")["state"] == "ready"
    assert len(nudges(w)) == 1
    w.clock.advance(minutes=2)  # snooze over, still idle: nudged again
    w.metrics.set_activity(item["instance_id"], w.clock(), 182)
    tick(w)
    assert len(nudges(w)) == 2


def test_snooze_limit(world):
    w = world
    item = ready_idle_for(w)
    for i in range(3):
        tick(w)
        dispatch(w.ctx, action("alice", "snooze", nudge_buttons(w)["snooze"]))
        assert f"({i + 1} of 3)" in w.slack.last_text()
        w.clock.advance(minutes=121)
        w.metrics.set_activity(item["instance_id"], w.clock(), 61)
    tick(w)
    assert "No snoozes left" in nudges(w)[-1]
    assert set(nudge_buttons(w)) == {"terminate_now"}
    # An old Snooze button clicked anyway:
    dispatch(w.ctx, action("alice", "snooze", {"owner": "alice", "session": item["session_id"]}))
    assert "Snooze limit reached" in w.slack.last_text()


def test_snooze_after_termination_was_claimed(world):
    w = world
    item = ready_idle_for(w)
    tick(w)
    snooze = nudge_buttons(w)["snooze"]
    w.clock.advance(minutes=31)
    w.metrics.set_activity(item["instance_id"], w.clock(), 92)
    tick(w)  # terminates
    dispatch(w.ctx, action("alice", "snooze", snooze))
    assert "no longer running" in w.slack.last_text()
    assert w.sessions.get("alice")["state"] == "terminating"


def test_snooze_landing_first_beats_the_terminating_tick(world):
    w = world
    item = ready_idle_for(w)
    tick(w)
    nudged_item = w.sessions.get("alice")
    dispatch(w.ctx, action("alice", "snooze", nudge_buttons(w)["snooze"]))
    # The tick read the row before the click; its conditional terminate must lose.
    from devbox import engine

    w.clock.advance(minutes=31)
    assert engine.stop(w.ctx, "alice", nudged_item, reason="idle", expect={"nudged_at": nudged_item["nudged_at"]}) is False
    assert w.sessions.get("alice")["state"] == "ready"
    assert ("terminate", item["instance_id"]) not in w.ec2.calls


def test_terminate_now_button(world):
    w = world
    item = ready_idle_for(w)
    tick(w)
    dispatch(w.ctx, action("alice", "terminate_now", nudge_buttons(w)["terminate_now"]))
    assert w.sessions.get("alice")["state"] == "terminating"
    assert ("terminate", item["instance_id"]) in w.ec2.calls


def test_single_busy_core_is_not_idle(world):
    w = world
    ready_idle_for(w, cores=1)
    tick(w)
    assert nudges(w) == []


def test_network_traffic_is_not_idle(world):
    w = world
    ready_idle_for(w, net=40)
    tick(w)
    assert nudges(w) == []


def test_gpu_use_is_not_idle(world):
    w = world
    ready_idle_for(w, gpu=60)
    tick(w)
    assert nudges(w) == []


def test_activity_after_a_nudge_clears_it(world):
    w = world
    item = ready_idle_for(w)
    tick(w)
    w.clock.advance(minutes=10)
    w.metrics.set_activity(item["instance_id"], w.clock(), 71, gpu=90)
    tick(w)
    assert "nudged_at" not in w.sessions.get("alice")
    w.clock.advance(minutes=30)
    tick(w)
    assert w.sessions.get("alice")["state"] == "ready"


def test_missing_metrics_alert_admins_once_and_never_terminate(world):
    w = world
    ready_idle_for(w, missing_last=20)
    tick(w)
    tick(w)
    w.clock.advance(hours=3)
    tick(w)
    alerts = [t for t in w.slack.dms_to(ADMIN.slack_user_id) if "No activity metrics" in t]
    assert len(alerts) == 1
    assert w.sessions.get("alice")["state"] == "ready"
    assert nudges(w) == []


def test_lifetime_warnings_then_termination(world):
    w = world
    item = to_ready(w)
    w.metrics.set_activity(item["instance_id"], w.clock(), 60, gpu=90)
    w.clock.advance(hours=47, minutes=1)
    w.metrics.set_activity(item["instance_id"], w.clock(), 60, gpu=90)
    tick(w)
    tick(w)
    warnings = [t for t in w.slack.dms_to(ALICE.slack_user_id) if "48-hour session limit" in t]
    assert len(warnings) == 1
    w.clock.advance(minutes=46)
    w.metrics.set_activity(item["instance_id"], w.clock(), 60, gpu=90)
    tick(w)
    assert len([t for t in w.slack.dms_to(ALICE.slack_user_id) if "48-hour session limit" in t]) == 2
    w.clock.advance(minutes=15)
    tick(w)
    assert w.sessions.get("alice")["state"] == "terminating"
    assert w.sessions.get("alice")["end_reason"] == "lifetime"


def test_capacity_block_end_warning(world):
    w = world
    from test_worker_up import block

    block(w, hours_left=3)  # usable until 2h30m from now
    item = to_ready(w, reservation_id="cr-0123456789abcdef0")
    w.clock.advance(hours=1, minutes=31)
    w.metrics.set_activity(item["instance_id"], w.clock(), 60, gpu=90)
    tick(w)
    assert any("the end of its capacity block" in t for t in w.slack.dms_to(ALICE.slack_user_id))
    w.clock.advance(hours=1)
    tick(w)
    # AWS reclaims block instances itself; the service doesn't terminate early.
    assert w.sessions.get("alice")["state"] == "ready"
