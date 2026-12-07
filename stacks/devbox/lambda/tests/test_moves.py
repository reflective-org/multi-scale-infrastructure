"""Zone moves (AE3): offered on no capacity, only on confirmation, and the old
volume stays home until the new box is actually up."""

import json

from devbox.ec2ops import LaunchError
from devbox.worker import dispatch

from conftest import ADMIN, ALICE, action, ec2_event
from helpers import tick, up


def offered(w):
    w.ec2.add_volume("alice", "us-east-2b")
    w.ec2.launch_errors["us-east-2b"] = LaunchError("ice", "InsufficientInstanceCapacity")
    item = up(w)
    assert item["state"] == "move_offered"
    return item


def buttons(w):
    blocks = [b for s, _, b in w.slack.dms if s == ALICE.slack_user_id and b][-1]
    return {e["action_id"] + ":" + json.loads(e["value"]).get("az", ""): json.loads(e["value"]) for e in blocks[1]["elements"]}


def click_move(w, user="alice", az="us-east-2a"):
    dispatch(w.ctx, action(user, "move", buttons(w)[f"move:{az}"]))


def finish_snapshot_and_restore(w):
    item = w.sessions.get("alice")
    w.ec2.snapshots[item["move_snapshot_id"]]["State"] = "completed"
    tick(w)  # restore
    item = w.sessions.get("alice")
    w.ec2.volumes[item["move_volume_id"]]["State"] = "available"
    tick(w)  # launch in the target zone
    return w.sessions.get("alice")


def test_ae3_no_capacity_offers_a_move_to_other_zones(world):
    w = world
    item = offered(w)
    assert item["move_targets"] == ["us-east-2a", "us-east-2c"]
    assert set(buttons(w)) == {"move:us-east-2a", "move:us-east-2c", "cancel_move:"}
    assert w.ec2.calls_of("create_move_snapshot") == []  # nothing happens without a click


def test_move_snapshots_restores_and_launches_in_the_target(world):
    w = world
    home = offered(w)["home_volume_id"]
    click_move(w)
    assert w.ec2.calls_of("create_move_snapshot") == [("create_move_snapshot", home)]
    assert w.sessions.get("alice")["state"] == "moving"

    item = finish_snapshot_and_restore(w)
    (restore,) = w.ec2.calls_of("restore_volume")
    assert restore[2] == "us-east-2a" and restore[3] == 500
    launch = w.ec2.calls_of("run_instance")[-1][1]
    assert launch["az"] == "us-east-2a" and launch["volume_id"] == item["launch_volume_id"]
    assert launch["attempt"] == 2  # a fresh ClientToken: the first one went to us-east-2b
    # Home is unchanged until the new box is up.
    assert item["home_volume_id"] == home and item["home_az"] == "us-east-2b"


def test_home_swaps_only_when_the_moved_box_is_ready(world):
    w = world
    home = offered(w)["home_volume_id"]
    click_move(w)
    item = finish_snapshot_and_restore(w)
    new_vol = item["launch_volume_id"]
    w.ec2.set_state(item["instance_id"], "running")
    dispatch(w.ctx, ec2_event(item["instance_id"], "running"))
    assert ("attach", item["instance_id"], new_vol) in w.ec2.calls
    w.metrics.booted.add(item["instance_id"])
    tick(w)
    after = w.sessions.get("alice")
    assert after["state"] == "ready"
    assert after["home_volume_id"] == new_vol and after["home_az"] == "us-east-2a"
    assert w.ec2.tag(new_vol)["devbox:home"] == "true"
    assert w.ec2.tag(home)["devbox:home"] == "superseded" and "devbox:superseded-at" in w.ec2.tag(home)
    assert any("home now lives in us-east-2a" in t for t in w.slack.dms_to(ALICE.slack_user_id))


def test_no_capacity_in_the_target_either_keeps_the_old_home(world):
    w = world
    home = offered(w)["home_volume_id"]
    click_move(w)
    w.ec2.launch_errors["us-east-2a"] = LaunchError("ice", "InsufficientInstanceCapacity")
    item = finish_snapshot_and_restore(w)
    assert item["state"] == "idle" and item["home_volume_id"] == home
    restored = next(v for v in w.ec2.volumes if v != home)
    assert w.ec2.tag(restored)["devbox:home"] == "superseded"
    assert "didn't work out" in w.slack.dms_to(ALICE.slack_user_id)[-1]


def test_moved_box_failing_to_boot_keeps_the_old_home(world):
    w = world
    home = offered(w)["home_volume_id"]
    click_move(w)
    item = finish_snapshot_and_restore(w)
    w.ec2.set_state(item["instance_id"], "running")
    dispatch(w.ctx, ec2_event(item["instance_id"], "running"))
    w.ec2.set_state(item["instance_id"], "terminated")
    dispatch(w.ctx, ec2_event(item["instance_id"], "terminated"))
    after = w.sessions.get("alice")
    assert after["state"] == "idle" and after["home_volume_id"] == home
    assert w.ec2.tag(item["launch_volume_id"])["devbox:home"] == "superseded"


def test_move_after_the_offer_expires_is_rejected(world):
    w = world
    offered(w)
    value = buttons(w)["move:us-east-2a"]
    w.clock.advance(minutes=16)
    dispatch(w.ctx, action("alice", "move", value))
    assert w.ec2.calls_of("create_move_snapshot") == []
    assert "expired" in w.slack.last_text()


def test_expired_offer_returns_to_idle_on_the_tick(world):
    w = world
    offered(w)
    w.clock.advance(minutes=16)
    tick(w)
    assert w.sessions.get("alice")["state"] == "idle"
    assert any("offer expired" in t for t in w.slack.dms_to(ALICE.slack_user_id))


def test_move_clicked_twice_snapshots_once(world):
    w = world
    offered(w)
    value = buttons(w)["move:us-east-2a"]
    dispatch(w.ctx, action("alice", "move", value))
    dispatch(w.ctx, action("alice", "move", value))
    assert len(w.ec2.calls_of("create_move_snapshot")) == 1


def test_someone_elses_buttons_do_nothing(world):
    w = world
    offered(w)
    for act, value in (("move", buttons(w)["move:us-east-2a"]), ("cancel_move", buttons(w)["cancel_move:"])):
        dispatch(w.ctx, action("bob", act, value))
        assert "someone else's" in w.slack.last_text()
    assert w.sessions.get("alice")["state"] == "move_offered"


def test_admin_may_answer_for_a_scientist(world):
    w = world
    offered(w)
    dispatch(w.ctx, action(ADMIN.username, "cancel_move", buttons(w)["cancel_move:"]))
    assert w.sessions.get("alice")["state"] == "idle"


def test_cancel_returns_to_idle(world):
    w = world
    offered(w)
    dispatch(w.ctx, action("alice", "cancel_move", buttons(w)["cancel_move:"]))
    assert w.sessions.get("alice")["state"] == "idle"
    assert "Cancelled" in w.slack.last_text()


def test_failed_snapshot_fails_the_move_cleanly(world):
    w = world
    home = offered(w)["home_volume_id"]
    click_move(w)
    w.ec2.snapshots[w.sessions.get("alice")["move_snapshot_id"]]["State"] = "error"
    tick(w)
    after = w.sessions.get("alice")
    assert after["state"] == "idle" and after["home_volume_id"] == home
    assert any("zone move failed: the snapshot failed" in t for t in w.slack.dms_to(ALICE.slack_user_id))


def test_move_that_never_finishes_times_out(world):
    w = world
    offered(w)
    click_move(w)
    w.clock.advance(minutes=121)
    tick(w)
    assert w.sessions.get("alice")["state"] == "idle"
    assert any("didn't finish within 120 minutes" in t for t in w.slack.dms_to(ADMIN.slack_user_id))


def test_down_during_an_offer_cancels_it(world):
    w = world
    offered(w)
    from conftest import command

    dispatch(w.ctx, command("alice", "down"))
    assert w.sessions.get("alice")["state"] == "idle"
