"""EC2 state-change events and their tick fallbacks: AE1 attach, AE6, races."""

from devbox.worker import dispatch

from conftest import ADMIN, ALICE, client_error, command, ec2_event
from helpers import tick, to_ready, up


def running(w, item):
    w.ec2.set_state(item["instance_id"], "running")
    dispatch(w.ctx, ec2_event(item["instance_id"], "running"))
    return w.sessions.get(item["username"])


def test_running_event_attaches_the_home_volume_and_boots(world):
    w = world
    item = running(w, up(w))
    assert w.ec2.calls_of("attach") == [("attach", item["instance_id"], item["home_volume_id"])]
    assert item["state"] == "booting"


def test_duplicate_running_events_attach_once(world):
    w = world
    item = up(w)
    running(w, item)
    running(w, item)
    tick(w)
    assert len(w.ec2.calls_of("attach")) == 1


def test_missed_running_event_is_recovered_by_the_tick(world):
    w = world
    item = up(w)
    w.ec2.set_state(item["instance_id"], "running")
    tick(w)
    assert w.sessions.get("alice")["state"] == "booting"
    assert len(w.ec2.calls_of("attach")) == 1


def test_attach_failure_terminates_and_tells_the_scientist(world):
    w = world
    w.ec2.attach_error = client_error("VolumeInUse")
    item = running(w, up(w))
    assert item["state"] == "terminating"
    assert ("terminate", item["instance_id"]) in w.ec2.calls
    assert any("couldn't attach your home volume (VolumeInUse)" in t for t in w.slack.dms_to(ALICE.slack_user_id))


def test_ready_needs_boot_complete_and_messages_once(world):
    w = world
    item = running(w, up(w))
    tick(w)
    assert w.sessions.get("alice")["state"] == "booting"
    w.metrics.booted.add(item["instance_id"])
    tick(w)
    tick(w)
    ready = [t for t in w.slack.dms_to(ALICE.slack_user_id) if "is ready" in t]
    assert len(ready) == 1
    assert "8×A100 40GB" in ready[0] and "scripts/devbox-ssh-config.sh alice" in ready[0]


def test_ae6_box_that_dies_while_booting_is_reported_as_a_boot_failure(world):
    w = world
    item = running(w, up(w))
    w.ec2.set_state(item["instance_id"], "terminated", "Client.InstanceInitiatedShutdown")
    dispatch(w.ctx, ec2_event(item["instance_id"], "terminated"))
    assert w.sessions.get("alice")["state"] == "idle"
    assert any("failed to boot" in t for t in w.slack.dms_to(ALICE.slack_user_id))
    assert any("get-console-output" in t for t in w.slack.dms_to(ADMIN.slack_user_id))
    # The home volume survives and stays home.
    assert w.sessions.get("alice")["home_volume_id"] == item["home_volume_id"]


def test_boot_timeout_terminates_and_alerts(world):
    w = world
    item = running(w, up(w))
    w.clock.advance(minutes=26)
    tick(w)
    assert w.sessions.get("alice")["state"] == "terminating"
    assert ("terminate", item["instance_id"]) in w.ec2.calls
    assert any("didn't finish booting" in t for t in w.slack.dms_to(ADMIN.slack_user_id))
    w.ec2.set_state(item["instance_id"], "terminated")
    tick(w)
    assert w.sessions.get("alice")["state"] == "idle"
    assert any("never finished booting" in t for t in w.slack.dms_to(ALICE.slack_user_id))


def test_terminated_after_down_closes_the_session_with_cost(world):
    w = world
    item = to_ready(w)
    w.clock.advance(hours=1)
    dispatch(w.ctx, command("alice", "down"))
    w.ec2.set_state(item["instance_id"], "terminated")
    dispatch(w.ctx, ec2_event(item["instance_id"], "terminated"))
    after = w.sessions.get("alice")
    assert after["state"] == "idle"
    assert "instance_id" not in after and "session_id" not in after
    assert after["home_volume_id"] == item["home_volume_id"]
    assert any("Your box is stopped. It ran 1h0" in t and "$21.9" in t for t in w.slack.dms_to(ALICE.slack_user_id))


def test_lost_terminated_event_is_recovered_by_the_tick(world):
    w = world
    item = to_ready(w)
    dispatch(w.ctx, command("alice", "down"))
    del w.ec2.instances[item["instance_id"]]  # aged out of DescribeInstances
    w.clock.advance(minutes=6)
    tick(w)
    assert w.sessions.get("alice")["state"] == "idle"


def test_just_launched_instance_missing_from_describe_is_not_taken_for_dead(world):
    w = world
    item = up(w)
    del w.ec2.instances[item["instance_id"]]  # EC2 hasn't caught up with RunInstances yet
    tick(w)
    assert w.sessions.get("alice")["state"] == "launching"
    assert w.slack.dms == []


def test_terminated_event_for_unknown_or_foreign_instance_is_ignored(world):
    w = world
    stray = w.ec2.add_instance("alice")
    w.ec2.set_state(stray, "terminated")
    dispatch(w.ctx, ec2_event(stray, "terminated"))
    dispatch(w.ctx, ec2_event("i-0notdevbox", "terminated"))
    assert w.slack.dms == []


def test_down_racing_run_instances_terminates_the_new_box(world, monkeypatch):
    w = world
    real = w.ec2.run_instance

    def run_then_down(**kw):
        iid = real(**kw)
        dispatch(w.ctx, command("alice", "down"))  # lands while RunInstances is in flight
        return iid

    monkeypatch.setattr(w.ec2, "run_instance", run_then_down)
    up(w)
    item = w.sessions.get("alice")
    assert item["state"] == "terminating" and item["instance_id"]
    assert ("terminate", item["instance_id"]) in w.ec2.calls


def test_shutdown_from_inside_a_ready_box_closes_the_session(world):
    w = world
    item = to_ready(w)
    w.ec2.set_state(item["instance_id"], "terminated", "Client.InstanceInitiatedShutdown")
    dispatch(w.ctx, ec2_event(item["instance_id"], "terminated"))
    assert w.sessions.get("alice")["state"] == "idle"
    assert any("Client.InstanceInitiatedShutdown" in t for t in w.slack.dms_to(ALICE.slack_user_id))


def test_worker_errors_are_reported_not_swallowed(world, monkeypatch):
    w = world

    def boom(*a, **k):
        raise RuntimeError("DescribeVolumes throttled")

    monkeypatch.setattr(w.ec2, "find_home_volumes", boom)
    up(w)
    assert "Something went wrong" in w.slack.last_text()
    assert any("RuntimeError" in t for t in w.slack.dms_to(ADMIN.slack_user_id))
