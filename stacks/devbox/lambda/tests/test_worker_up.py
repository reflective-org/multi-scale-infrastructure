"""/gpu up, down and status: AE1, AE2, AE4 and the capacity-block checks."""

from datetime import UTC, datetime

from devbox.ec2ops import LaunchError
from devbox.worker import dispatch

from conftest import ADMIN, ALICE, BOB, command
from helpers import to_ready, up


def run_calls(w):
    return [c[1] for c in w.ec2.calls_of("run_instance")]


def test_ae1_first_up_creates_home_in_preferred_zone_and_launches_there(world):
    w = world
    item = up(w)
    assert w.ec2.calls_of("create_home_volume") == [("create_home_volume", "alice", "us-east-2b", 500)]
    (call,) = run_calls(w)
    assert call["az"] == "us-east-2b"
    assert call["instance_type"] == "p4d.24xlarge"  # the default size: 8×A100
    assert call["volume_id"] == item["home_volume_id"]
    assert call["session_id"] == item["session_id"] and call["attempt"] == 1
    assert item["state"] == "launching"
    assert item["instance_id"] and item["home_az"] == "us-east-2b"
    assert "Launching 8×A100 40GB" in w.slack.last_text()


def test_sizes_map_to_instance_types(world):
    w = world
    up(w, "alice", size="small")
    up(w, "bob", size="h100")
    assert [c["instance_type"] for c in run_calls(w)] == ["p5.4xlarge", "p5.48xlarge"]


def test_existing_home_volume_is_reused(world):
    w = world
    first = up(w)
    dispatch(w.ctx, command("alice", "down"))
    w.ec2.set_state(first["instance_id"], "terminated")
    from helpers import tick

    tick(w)
    assert w.sessions.get("alice")["state"] == "idle"
    second = up(w)
    assert len(w.ec2.calls_of("create_home_volume")) == 1
    assert second["home_volume_id"] == first["home_volume_id"]


def test_lost_row_adopts_the_tagged_volume_instead_of_creating_one(world):
    w = world
    vol = w.ec2.add_volume("alice", "us-east-2c")
    item = up(w)
    assert w.ec2.calls_of("create_home_volume") == []
    assert item["home_volume_id"] == vol and item["home_az"] == "us-east-2c"
    assert run_calls(w)[0]["az"] == "us-east-2c"


def test_two_tagged_volumes_alert_admins_and_launch_nothing(world):
    w = world
    w.ec2.add_volume("alice", "us-east-2a")
    w.ec2.add_volume("alice", "us-east-2b")
    item = up(w)
    assert item["state"] == "idle"
    assert run_calls(w) == [] and w.ec2.calls_of("create_home_volume") == []
    assert any("Retag" in t for t in w.slack.dms_to(ADMIN.slack_user_id))


def test_ae2_second_up_while_launching_launches_nothing(world):
    w = world
    up(w)
    up(w)
    assert len(run_calls(w)) == 1
    assert "already have a session (starting)" in w.slack.last_text()


def test_up_while_previous_box_shuts_down_waits(world):
    w = world
    to_ready(w)
    dispatch(w.ctx, command("alice", "down"))
    up(w)
    assert len(run_calls(w)) == 1
    assert "still shutting down" in w.slack.last_text()


def test_ae4_quota_names_holders_and_returns_to_idle(world):
    w = world
    up(w, "alice")
    up(w, "bob", size="small")
    w.ec2.launch_errors["us-east-2a"] = LaunchError("quota", "VcpuLimitExceeded")
    item = up(w, "carol")
    assert item["state"] == "idle"
    text = w.slack.last_text()
    assert "quota is in use: alice (8×A100 40GB (p4d.24xlarge)), bob (1×H100 80GB (p5.4xlarge))" in text
    assert "/gpu up small" in text


def test_quota_with_nobody_running_explains_the_account_limit(world):
    w = world
    w.ec2.launch_errors["us-east-2b"] = LaunchError("quota", "VcpuLimitExceeded")
    up(w, "alice", size="h100")
    text = w.slack.last_text()
    assert "too small for 8×H100" in text and "/gpu up a100" in text


def test_unsupported_suggests_another_size(world):
    w = world
    w.ec2.launch_errors["us-east-2b"] = LaunchError("unsupported", "Unsupported")
    item = up(w, "alice", size="small")
    assert item["state"] == "idle"
    assert "isn't offered in us-east-2b" in w.slack.last_text() and "/gpu up a100" in w.slack.last_text()


def test_other_launch_errors_alert_admins(world):
    w = world
    w.ec2.launch_errors["us-east-2b"] = LaunchError("other", "UnauthorizedOperation", "denied")
    up(w)
    assert "UnauthorizedOperation" in w.slack.last_text()
    assert any("UnauthorizedOperation" in t for t in w.slack.dms_to(ADMIN.slack_user_id))
    assert w.sessions.get("alice")["state"] == "idle"


def test_down_terminates_and_keeps_the_volume(world):
    w = world
    item = to_ready(w)
    dispatch(w.ctx, command("alice", "down"))
    assert w.ec2.calls_of("terminate") == [("terminate", item["instance_id"])]
    assert w.sessions.get("alice")["state"] == "terminating"
    assert item["home_volume_id"] in w.ec2.volumes
    assert "home volume is kept" in w.slack.last_text()


def test_down_with_nothing_running(world):
    dispatch(world.ctx, command("alice", "down"))
    assert world.slack.last_text() == "No box is running."


def test_admin_down_stops_another_and_tells_them(world):
    w = world
    to_ready(w, "bob")
    payload = command(ADMIN.username, "down")
    payload["target_user"] = "bob"
    dispatch(w.ctx, payload)
    assert w.sessions.get("bob")["state"] == "terminating"
    assert any("stopped your dev box" in t for t in w.slack.dms_to(BOB.slack_user_id))


def test_status_shows_size_uptime_and_cost(world):
    w = world
    to_ready(w)
    w.clock.advance(hours=2)
    dispatch(w.ctx, command("alice", "status"))
    text = w.slack.last_text()
    assert "*Running*: 8×A100 40GB (p4d.24xlarge) in us-east-2b" in text
    assert "Up 2h00m, about $43.92 so far" in text


def test_status_all_lists_active_sessions(world):
    w = world
    to_ready(w, "alice")
    up(w, "bob", size="small")
    dispatch(w.ctx, command(ADMIN.username, "status_all"))
    text = w.slack.last_text()
    assert text.startswith("2 session(s)")
    assert "alice: running" in text and "bob: starting" in text


# --- capacity blocks -------------------------------------------------------------


def block(w, state="active", az="us-east-2b", allowed=True, itype="p5.48xlarge", hours_left=24):
    w.ec2.reservations["cr-0123456789abcdef0"] = {
        "CapacityReservationId": "cr-0123456789abcdef0",
        "State": state,
        "AvailabilityZone": az,
        "InstanceType": itype,
        "EndDate": datetime.fromtimestamp(w.clock() + hours_left * 3600, UTC),
        "Tags": [{"Key": "devbox:allowed", "Value": "true"}] if allowed else [],
    }


def test_block_launch_targets_the_reservation(world):
    w = world
    block(w)
    item = up(w, reservation_id="cr-0123456789abcdef0")
    (call,) = run_calls(w)
    assert call["reservation_id"] == "cr-0123456789abcdef0"
    assert call["instance_type"] == "p5.48xlarge"
    assert item["block_end"] == int(w.clock() + 24 * 3600 - 1800)


def test_block_without_devbox_tag_is_refused(world):
    w = world
    block(w, allowed=False)
    up(w, reservation_id="cr-0123456789abcdef0")
    assert run_calls(w) == []
    assert "devbox:allowed=true" in w.slack.last_text()


def test_block_not_yet_active_is_refused(world):
    w = world
    block(w, state="scheduled")
    up(w, reservation_id="cr-0123456789abcdef0")
    assert run_calls(w) == [] and "is scheduled" in w.slack.last_text()


def test_block_nearly_over_is_refused(world):
    w = world
    block(w, hours_left=1)  # 30 minutes usable before AWS reclaims it
    up(w, reservation_id="cr-0123456789abcdef0")
    assert run_calls(w) == [] and "less than an hour" in w.slack.last_text()


def test_block_in_another_zone_offers_a_move(world):
    w = world
    w.ec2.add_volume("alice", "us-east-2b")
    block(w, az="us-east-2a")
    item = up(w, reservation_id="cr-0123456789abcdef0")
    assert run_calls(w) == []
    assert item["state"] == "move_offered" and item["move_targets"] == ["us-east-2a"]
    assert any("Capacity block" in t for t in w.slack.dms_to(ALICE.slack_user_id))


# --- quota groups (P vs G and VT) ---------------------------------------------------


def test_quota_group_of_instance_types():
    from devbox.config import quota_group

    assert quota_group("p4d.24xlarge") == quota_group("p5.4xlarge") == "P"
    assert quota_group("g6e.4xlarge") == quota_group("g5.xlarge") == quota_group("vt1.3xlarge") == "G and VT"
    assert quota_group("m7i.large") == quota_group("") == "Standard"


def test_g_sizes_launch_their_instance_types(world):
    w = world
    up(w, "alice", size="l40s")
    up(w, "bob", size="l40s4")
    assert [c["instance_type"] for c in run_calls(w)] == ["g6e.4xlarge", "g6e.12xlarge"]


def test_g_quota_error_names_only_g_holders(world):
    w = world
    up(w, "alice")  # a100: P quota, irrelevant to a G launch
    up(w, "bob", size="l40s")
    w.ec2.launch_errors["us-east-2a"] = LaunchError("quota", "VcpuLimitExceeded")
    up(w, "carol", size="l40s4")
    text = w.slack.last_text()
    assert "On-Demand G and VT quota is in use: bob (1×L40S 48GB (g6e.4xlarge))" in text
    assert "alice" not in text
    assert "/gpu up l40s`" in text  # the smaller G size


def test_p_quota_error_ignores_g_sessions_and_offers_a_g_size(world):
    w = world
    up(w, "bob", size="l40s4")
    w.ec2.launch_errors["us-east-2b"] = LaunchError("quota", "VcpuLimitExceeded")
    up(w, "alice", size="small")  # the smallest P size: nothing smaller in P
    text = w.slack.last_text()
    assert "On-Demand P quota is too small for 1×H100 80GB" in text and "bob" not in text
    assert "`/gpu up l40s` (1×L40S 48GB), which uses the separate G and VT quota" in text
