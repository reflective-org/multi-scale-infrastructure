"""Offline fixtures: a moto DynamoDB table plus in-memory fakes for EC2, Slack,
CloudWatch metrics and the registry. Nothing here touches AWS or Slack."""

from __future__ import annotations

import itertools
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from devbox.config import Config, Size
from devbox.ec2ops import HOME_TAG, SUPERSEDED_TAG, Instance, LaunchError
from devbox.engine import Ctx
from devbox.metrics import Series
from devbox.registry import Scientist
from devbox.state import Sessions

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")

T0 = 1_800_000_000.0  # a fixed "now"

SIZES = {
    "a100": Size("a100", "p4d.24xlarge", "8×A100 40GB", 21.96),
    "h100": Size("h100", "p5.48xlarge", "8×H100 80GB", 55.04),
    "small": Size("small", "p5.4xlarge", "1×H100 80GB", 6.88),
    "l40s": Size("l40s", "g6e.4xlarge", "1×L40S 48GB", 3.00),
    "l40s4": Size("l40s4", "g6e.12xlarge", "4×L40S 48GB", 10.49),
}


def make_config(**over) -> Config:
    base = dict(
        secret_arn="arn:aws:secretsmanager:us-east-2:123456789012:secret:multi-scale-devbox/slack-AbCdEf",
        registry_path="/multi-scale-devbox/scientists",
        sizes=SIZES,
        default_size="a100",
        worker_function="multi-scale-devbox-worker",
        slack_team_id="T0TEAM",
        slack_app_id="A0APP",
        table_name="sessions",
        region="us-east-2",
        launch_template_id="lt-0123456789abcdef0",
        subnets_by_az={"us-east-2a": "subnet-a", "us-east-2b": "subnet-b", "us-east-2c": "subnet-c"},
        base_tags={"Project": "multi-scale-devbox", "Stack": "devbox"},
    )
    base.update(over)
    return Config(**base)


class Clock:
    def __init__(self, t: float = T0):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, minutes: float = 0, hours: float = 0, days: float = 0) -> None:
        self.t += minutes * 60 + hours * 3600 + days * 86400


def client_error(code: str, message: str = "") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": message}}, "Op")


class FakeEc2:
    """Stands in for devbox.ec2ops.Ec2 (same method names), recording calls."""

    def __init__(self, clock: Clock):
        self.clock = clock
        self.volumes: dict[str, dict] = {}
        self.instances: dict[str, Instance] = {}
        self.snapshots: dict[str, dict] = {}
        self.reservations: dict[str, dict] = {}
        self.calls: list[tuple] = []
        self.launch_errors: dict[str, LaunchError] = {}  # az -> error
        self.attach_error: ClientError | None = None
        self.offered = {"us-east-2a", "us-east-2b", "us-east-2c"}
        self.volume_never_available = False
        self.mark_home_error: Exception | None = None
        self._ids = itertools.count(1)

    def _id(self, prefix: str) -> str:
        return f"{prefix}-{next(self._ids):017x}"

    def calls_of(self, name: str) -> list[tuple]:
        return [c for c in self.calls if c[0] == name]

    # volumes
    def add_volume(self, owner: str, az: str, home: str = "true", state: str = "available", size: int = 500, **tags) -> str:
        vid = self._id("vol")
        from datetime import UTC, datetime

        self.volumes[vid] = {
            "CreateTime": datetime.fromtimestamp(self.clock(), UTC),
            "VolumeId": vid,
            "AvailabilityZone": az,
            "State": state,
            "Size": size,
            "Tags": [{"Key": k, "Value": v} for k, v in {"Stack": "devbox", "Owner": owner, HOME_TAG: home, **tags}.items()],
        }
        return vid

    def tag(self, vid: str) -> dict:
        return {t["Key"]: t["Value"] for t in self.volumes[vid]["Tags"]}

    def _set_tags(self, vid: str, **tags) -> None:
        cur = self.tag(vid)
        cur.update(tags)
        self.volumes[vid]["Tags"] = [{"Key": k, "Value": v} for k, v in cur.items()]

    def find_home_volumes(self, username):
        return [
            v
            for v in self.volumes.values()
            if self.tag(v["VolumeId"]).get("Owner") == username and self.tag(v["VolumeId"]).get(HOME_TAG) == "true"
        ]

    def create_home_volume(self, username, az, size_gib):
        self.calls.append(("create_home_volume", username, az, size_gib))
        return self.add_volume(username, az, state="creating", size=size_gib)

    def wait_volume_available(self, volume_id):
        if self.volume_never_available:
            return False
        self.volumes[volume_id]["State"] = "available"
        return True

    def describe_volume(self, volume_id):
        return self.volumes.get(volume_id)

    def mark_superseded(self, volume_id, now):
        self.calls.append(("mark_superseded", volume_id))
        self._set_tags(volume_id, **{SUPERSEDED_TAG: str(int(now)), HOME_TAG: "superseded"})

    def mark_home(self, volume_id):
        self.calls.append(("mark_home", volume_id))
        if self.mark_home_error:
            raise self.mark_home_error
        self._set_tags(volume_id, **{HOME_TAG: "true"})

    def list_pending_restores(self):
        return [v for v in self.volumes.values() if self.tag(v["VolumeId"]).get(HOME_TAG) == "pending"]

    def list_superseded_volumes(self):
        return [v for v in self.volumes.values() if SUPERSEDED_TAG in self.tag(v["VolumeId"])]

    def delete_volume(self, volume_id):
        self.calls.append(("delete_volume", volume_id))
        del self.volumes[volume_id]

    # snapshots and moves
    def create_move_snapshot(self, volume_id, username):
        sid = self._id("snap")
        self.calls.append(("create_move_snapshot", volume_id))
        from datetime import UTC, datetime

        self.snapshots[sid] = {
            "SnapshotId": sid,
            "State": "pending",
            "VolumeId": volume_id,
            "StartTime": datetime.fromtimestamp(self.clock(), UTC),
        }
        return sid

    def snapshot_state(self, snapshot_id):
        return self.snapshots[snapshot_id]["State"] if snapshot_id in self.snapshots else "error"

    def restore_volume(self, snapshot_id, az, size_gib, username):
        self.calls.append(("restore_volume", snapshot_id, az, size_gib))
        return self.add_volume(username, az, home="pending", state="creating", size=size_gib)

    def list_move_snapshots(self):
        return list(self.snapshots.values())

    def delete_snapshot(self, snapshot_id):
        self.calls.append(("delete_snapshot", snapshot_id))
        del self.snapshots[snapshot_id]

    # instances
    def run_instance(self, **kw):
        self.calls.append(("run_instance", kw))
        if kw["az"] in self.launch_errors:
            raise self.launch_errors[kw["az"]]
        iid = self._id("i")
        self.instances[iid] = Instance(
            iid,
            "pending",
            {"Stack": "devbox", "Owner": kw["username"], "devbox:home-volume": kw["volume_id"], "devbox:session": kw["session_id"]},
            self.clock(),
        )
        return iid

    def add_instance(self, owner: str, state: str = "running", launched_minutes_ago: float = 60) -> str:
        iid = self._id("i")
        self.instances[iid] = Instance(iid, state, {"Stack": "devbox", "Owner": owner}, self.clock() - launched_minutes_ago * 60)
        return iid

    def set_state(self, iid: str, state: str, reason: str = "") -> None:
        self.instances[iid].state = state
        self.instances[iid].state_reason = reason

    def describe_instance(self, instance_id):
        return self.instances.get(instance_id)

    def list_devbox_instances(self):
        return {k: v for k, v in self.instances.items() if v.tags.get("Stack") == "devbox"}

    def attach(self, instance_id, volume_id):
        self.calls.append(("attach", instance_id, volume_id))
        if self.attach_error:
            raise self.attach_error

    def terminate(self, instance_id):
        self.calls.append(("terminate", instance_id))
        if instance_id in self.instances:
            self.instances[instance_id].state = "shutting-down"

    def offering_azs(self, instance_type):
        return set(self.offered)

    def describe_reservation(self, reservation_id):
        return self.reservations.get(reservation_id)


@dataclass
class FakeSlack:
    dms: list[tuple] = field(default_factory=list)
    responses: list[tuple] = field(default_factory=list)
    failing: bool = False

    def dm(self, slack_user_id, text, blocks=None):
        if self.failing:
            return False
        self.dms.append((slack_user_id, text, blocks))
        return True

    def respond(self, response_url, text, blocks=None, replace_original=False):
        self.responses.append((response_url, text, blocks, replace_original))

    def dms_to(self, slack_id: str) -> list[str]:
        return [t for s, t, _ in self.dms if s == slack_id]

    def last_text(self) -> str:
        return self.responses[-1][1] if self.responses else ""


class FakeMetrics:
    def __init__(self):
        self.series: dict[str, dict[str, Series]] = {}
        self.booted: set[str] = set()

    def set_activity(self, iid: str, now: float, minutes: int, gpu=0.0, cores=0.0, net=0.0, missing_last: int = 0):
        ts = [now - (minutes - i) * 60 for i in range(minutes - missing_last)]
        self.series[iid] = {
            "GPUUtilMax": Series(list(ts), [float(gpu)] * len(ts)),
            "BusyCores": Series(list(ts), [float(cores)] * len(ts)),
            "NetworkMbps": Series(list(ts), [float(net)] * len(ts)),
        }

    def activity(self, iid, start, end):
        out = {}
        for name, s in self.series.get(iid, {}).items():
            pts = [(t, v) for t, v in zip(s.timestamps, s.values, strict=True) if start <= t <= end]
            out[name] = Series([t for t, _ in pts], [v for _, v in pts])
        for name in ("GPUUtilMax", "BusyCores", "NetworkMbps"):
            out.setdefault(name, Series([], []))
        return out

    def boot_complete(self, iid, since, now):
        return iid in self.booted


class FakeRegistry:
    def __init__(self, scientists: list[Scientist]):
        self._s = {s.username: s for s in scientists}

    def all(self):
        return dict(self._s)

    def get(self, u):
        return self._s.get(u)

    def by_slack_id(self, sid):
        return next((s for s in self._s.values() if s.slack_user_id == sid), None)

    def admins(self):
        return [s for s in self._s.values() if s.admin]


ALICE = Scientist("alice", 2001, "UALICE", 500, "us-east-2b")
BOB = Scientist("bob", 2002, "UBOB", 500, "us-east-2a")
CAROL = Scientist("carol", 2003, "UCAROL", 500, "us-east-2a")
ADMIN = Scientist("root_admin", 2004, "UADMIN", 500, "us-east-2a", admin=True)


@pytest.fixture
def table():
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-east-2")
        t = ddb.create_table(
            TableName="sessions",
            KeySchema=[{"AttributeName": "username", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "username", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield t


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def world(table, clock):
    """Everything a worker invocation needs, wired to fakes."""
    ec2 = FakeEc2(clock)
    slack = FakeSlack()
    metrics = FakeMetrics()
    ctx = Ctx(
        cfg=make_config(),
        sessions=Sessions(table),
        ec2=ec2,  # type: ignore[arg-type]
        registry=FakeRegistry([ALICE, BOB, CAROL, ADMIN]),  # type: ignore[arg-type]
        slack=slack,  # type: ignore[arg-type]
        metrics=metrics,  # type: ignore[arg-type]
        now=clock,
    )

    class W:
        pass

    w = W()
    w.ctx, w.ec2, w.slack, w.metrics, w.clock, w.sessions = ctx, ec2, slack, metrics, clock, ctx.sessions
    return w


def command(user: str, name: str, **kw) -> dict:
    return {"kind": "command", "user": user, "command": {"name": name, **kw}, "response_url": "https://hooks.slack.com/commands/T/1/x"}


def action(user: str, action_id: str, value: dict) -> dict:
    return {"kind": "action", "user": user, "action": action_id, "value": value, "response_url": "https://hooks.slack.com/actions/T/1/y"}


def ec2_event(iid: str, state: str) -> dict:
    return {"source": "aws.ec2", "detail-type": "EC2 Instance State-change Notification", "detail": {"instance-id": iid, "state": state}}
