"""Shared steps for driving a session through the worker."""

from __future__ import annotations

from devbox.worker import dispatch

from conftest import command, ec2_event


def up(w, user="alice", **kw):
    dispatch(w.ctx, command(user, "up", **kw))
    return w.sessions.get(user)


def tick(w):
    dispatch(w.ctx, {"kind": "tick"})


def to_ready(w, user="alice", **kw) -> dict:
    """/gpu up -> running event -> BootComplete -> tick: a ready session."""
    item = up(w, user, **kw)
    iid = item["instance_id"]
    w.ec2.set_state(iid, "running")
    dispatch(w.ctx, ec2_event(iid, "running"))
    w.metrics.booted.add(iid)
    tick(w)
    item = w.sessions.get(user)
    assert item["state"] == "ready", item
    return item
