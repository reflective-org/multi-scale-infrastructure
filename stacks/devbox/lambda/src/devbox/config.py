"""Runtime configuration, read from Lambda environment variables.

Every value here is set by stacks/devbox/lambda.tf. None of it is secret: the
Slack credentials are fetched from Secrets Manager by ARN (slack.py).
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field


def quota_group(instance_type: str) -> str:
    """The On-Demand vCPU quota an instance type counts against.

    EC2 meters vCPUs per family group, each with its own quota: p4d and p5 share
    "P" (L-417A185B); g5, g6 and g6e share "G and VT" (L-DB2E81BA).
    """
    family = re.match(r"[a-z]+", instance_type or "")
    return {"p": "P", "g": "G and VT", "vt": "G and VT"}.get(family.group(0) if family else "", "Standard")


@dataclass(frozen=True)
class Size:
    name: str
    instance_type: str
    gpus: str
    hourly_usd: float


@dataclass(frozen=True)
class Config:
    secret_arn: str
    registry_path: str
    sizes: dict[str, Size]
    default_size: str
    # Ingress only.
    worker_function: str = ""
    slack_team_id: str = ""
    slack_app_id: str = ""
    # Worker only.
    table_name: str = ""
    region: str = ""
    launch_template_id: str = ""
    subnets_by_az: dict[str, str] = field(default_factory=dict)
    base_tags: dict[str, str] = field(default_factory=dict)
    metric_namespace: str = "MultiScale/Devbox"
    home_device_name: str = "/dev/sdf"
    idle_minutes: int = 60
    idle_gpu_pct: float = 5
    idle_busy_cores: float = 1
    idle_network_mbps: float = 5
    idle_grace_minutes: int = 30
    snooze_minutes: int = 120
    max_snoozes: int = 3
    max_session_hours: int = 48
    boot_timeout_minutes: int = 25
    launch_timeout_minutes: int = 10
    attach_timeout_minutes: int = 10
    terminate_timeout_minutes: int = 10
    move_offer_minutes: int = 15
    move_timeout_minutes: int = 120
    missing_metrics_minutes: int = 15
    reaper_grace_minutes: int = 10
    superseded_retention_days: int = 14
    volume_init_rate_mibps: int = 300

    def size(self, name: str | None) -> Size | None:
        return self.sizes.get(name or self.default_size)

    def size_for_type(self, instance_type: str) -> Size | None:
        for s in self.sizes.values():
            if s.instance_type == instance_type:
                return s
        return None

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Config:
        env = os.environ if env is None else env
        sizes = {name: Size(name, v["instance_type"], v["gpus"], float(v["hourly_usd"])) for name, v in json.loads(env["SIZES"]).items()}

        def num(key: str, default: float) -> float:
            return float(env[key]) if env.get(key) else default

        def whole(key: str, default: int) -> int:
            return int(float(env[key])) if env.get(key) else default

        return cls(
            secret_arn=env["SECRET_ARN"],
            registry_path=env["REGISTRY_PATH"],
            sizes=sizes,
            default_size=env["DEFAULT_SIZE"],
            worker_function=env.get("WORKER_FUNCTION", ""),
            slack_team_id=env.get("SLACK_TEAM_ID", ""),
            slack_app_id=env.get("SLACK_APP_ID", ""),
            table_name=env.get("TABLE_NAME", ""),
            region=env.get("AWS_REGION", ""),
            launch_template_id=env.get("LAUNCH_TEMPLATE_ID", ""),
            subnets_by_az=json.loads(env.get("SUBNETS_BY_AZ", "{}")),
            base_tags=json.loads(env.get("BASE_TAGS", "{}")),
            metric_namespace=env.get("METRIC_NAMESPACE", "MultiScale/Devbox"),
            home_device_name=env.get("HOME_DEVICE_NAME", "/dev/sdf"),
            idle_minutes=whole("IDLE_MINUTES", 60),
            idle_gpu_pct=num("IDLE_GPU_PCT", 5),
            idle_busy_cores=num("IDLE_BUSY_CORES", 1),
            idle_network_mbps=num("IDLE_NETWORK_MBPS", 5),
            idle_grace_minutes=whole("IDLE_GRACE_MINUTES", 30),
            snooze_minutes=whole("SNOOZE_MINUTES", 120),
            max_snoozes=whole("MAX_SNOOZES", 3),
            max_session_hours=whole("MAX_SESSION_HOURS", 48),
            boot_timeout_minutes=whole("BOOT_TIMEOUT_MINUTES", 25),
            superseded_retention_days=whole("SUPERSEDED_RETENTION_DAYS", 14),
            volume_init_rate_mibps=whole("VOLUME_INIT_RATE_MIBPS", 300),
        )
