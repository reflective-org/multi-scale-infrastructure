import json

from devbox.config import Config
from devbox.registry import Registry
from devbox.worker import dispatch

from conftest import make_config


class Ssm:
    def __init__(self):
        self.calls = 0

    def get_parameters_by_path(self, **kw):
        self.calls += 1
        entry = lambda u, sid, admin=False: {  # noqa: E731
            "Value": json.dumps(
                {
                    "username": u,
                    "uid": 2000,
                    "slack_user_id": sid,
                    "home_volume_gib": 500,
                    "preferred_az": "us-east-2a",
                    "ssh_public_key": "ssh-ed25519 AAAA",
                    "admin": admin,
                }
            )
        }
        if "NextToken" not in kw:
            return {"Parameters": [entry("alice", "UA")], "NextToken": "t"}
        return {"Parameters": [entry("root", "UR", True)]}


def test_registry_pages_caches_and_expires():
    now = [0.0]
    ssm = Ssm()
    reg = Registry(ssm, "/multi-scale-devbox/scientists", now=lambda: now[0])
    assert reg.by_slack_id("UA").username == "alice"
    assert [a.username for a in reg.admins()] == ["root"]
    assert ssm.calls == 2
    reg.get("alice")
    assert ssm.calls == 2
    now[0] += 301
    reg.get("alice")
    assert ssm.calls == 4


def test_config_from_env():
    env = {
        "SECRET_ARN": "arn",
        "REGISTRY_PATH": "/p",
        "SIZES": json.dumps({"a100": {"instance_type": "p4d.24xlarge", "gpus": "8×A100 40GB", "hourly_usd": 21.96}}),
        "DEFAULT_SIZE": "a100",
        "SUBNETS_BY_AZ": json.dumps({"us-east-2a": "subnet-1"}),
        "IDLE_MINUTES": "45",
        "IDLE_GPU_PCT": "7.5",
    }
    cfg = Config.from_env(env)
    assert cfg.size(None).instance_type == "p4d.24xlarge"
    assert cfg.size_for_type("p4d.24xlarge").name == "a100"
    assert cfg.idle_minutes == 45 and cfg.idle_gpu_pct == 7.5
    assert cfg.subnets_by_az == {"us-east-2a": "subnet-1"}
    assert make_config().size("nope") is None


def test_unknown_events_are_ignored(world):
    assert dispatch(world.ctx, {"something": "else"}) == {"handled": None}
    assert dispatch(world.ctx, {"source": "aws.ec2", "detail": {"instance-id": "i-1", "state": "stopping"}}) == {"handled": "ec2"}
