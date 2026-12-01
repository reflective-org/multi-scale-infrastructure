import pytest

from devbox.state import IDLE, LAUNCHING, READY, Conflict, Sessions


def test_absent_row_reads_as_idle(table):
    assert Sessions(table).get("alice") == {"username": "alice", "state": IDLE}


def test_first_transition_creates_the_row_and_a_second_conflicts(table):
    s = Sessions(table)
    s.transition("alice", from_states=[IDLE], to_state=LAUNCHING, now=100, set={"session_id": "a"})
    with pytest.raises(Conflict) as e:
        s.transition("alice", from_states=[IDLE], to_state=LAUNCHING, now=101, set={"session_id": "b"})
    assert e.value.current["session_id"] == "a"


def test_returning_to_idle_clears_session_fields_but_keeps_home(table):
    s = Sessions(table)
    s.transition("alice", from_states=[IDLE], to_state=LAUNCHING, now=1, set={"session_id": "a", "instance_id": "i-1"})
    s.update("alice", in_states=[LAUNCHING], set={"home_volume_id": "vol-1", "home_az": "us-east-2b"})
    item = s.transition("alice", from_states=[LAUNCHING], to_state=IDLE, now=2)
    assert item == {"username": "alice", "state": IDLE, "state_since": 2, "home_volume_id": "vol-1", "home_az": "us-east-2b"}


def test_expect_equality_absence_and_comparisons(table):
    s = Sessions(table)
    s.transition("alice", from_states=[IDLE], to_state=READY, now=1, set={"session_id": "a", "snoozes": 2})
    with pytest.raises(Conflict):
        s.update("alice", in_states=[READY], set={"x": 1}, expect={"session_id": "other"})
    s.update("alice", in_states=[READY], set={"nudged_at": 5}, expect={"nudged_at": None})
    with pytest.raises(Conflict):
        s.update("alice", in_states=[READY], set={"nudged_at": 6}, expect={"nudged_at": None})
    s.update("alice", in_states=[READY], set={"snoozes": 3}, expect={"snoozes": ("<", 3)})
    with pytest.raises(Conflict):
        s.update("alice", in_states=[READY], set={"snoozes": 4}, expect={"snoozes": ("<", 3)})
    with pytest.raises(Conflict):
        s.update("alice", in_states=[READY], set={"y": 1}, expect={"nudged_at": (">", 5)})


def test_lists_and_floats_round_trip(table):
    s = Sessions(table)
    item = s.transition("alice", from_states=[IDLE], to_state=LAUNCHING, now=1.5, set={"move_targets": ["a", "b"], "rate": 6.88})
    assert item["move_targets"] == ["a", "b"] and item["rate"] == 6.88 and item["state_since"] == 1


def test_all_pages(table):
    s = Sessions(table)
    for u in ("a", "b", "c"):
        s.transition(u, from_states=[IDLE], to_state=LAUNCHING, now=1)
    assert sorted(i["username"] for i in s.all()) == ["a", "b", "c"]
