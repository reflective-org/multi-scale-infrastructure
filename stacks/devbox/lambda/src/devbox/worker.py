"""Worker Lambda: commands and clicks from ingress, EC2 events, and the tick.

Invoked asynchronously with zero retries (lambda.tf): a failed invocation is
never replayed, and the tick reconciles whatever it left half-done.
"""

from __future__ import annotations

import json
import time
from typing import Any

from . import engine, watcher
from .config import Config
from .ec2ops import Ec2
from .engine import Ctx
from .metrics import Metrics
from .registry import Registry
from .slack import SecretCache, SlackClient
from .state import Sessions

_base: Ctx | None = None


def _build() -> Ctx:
    import boto3
    from botocore.config import Config as BotoConfig

    cfg = Config.from_env()
    # Few retries: capacity errors are answers, not transient faults.
    ec2 = boto3.client("ec2", config=BotoConfig(retries={"max_attempts": 3, "mode": "standard"}))
    return Ctx(
        cfg=cfg,
        sessions=Sessions(boto3.resource("dynamodb").Table(cfg.table_name)),
        ec2=Ec2(ec2, cfg),
        registry=Registry(boto3.client("ssm"), cfg.registry_path),
        slack=SlackClient(SecretCache(boto3.client("secretsmanager"), cfg.secret_arn)),
        metrics=Metrics(boto3.client("cloudwatch"), cfg.metric_namespace),
        now=time.time,
    )


def handler(event: dict, context: Any = None, ctx: Ctx | None = None) -> dict:
    global _base
    if ctx is None:
        if _base is None:
            _base = _build()
        ctx = _base
    return dispatch(ctx, event)


def dispatch(ctx: Ctx, event: dict) -> dict:
    if event.get("source") == "aws.ec2":
        engine.handle_ec2_event(ctx, event)
        return {"handled": "ec2"}
    kind = event.get("kind")
    if kind == "tick":
        watcher.tick(ctx)
        return {"handled": "tick"}
    if kind in ("command", "action"):
        # A per-request copy, so the reply goes to this request's response_url.
        req = Ctx(**{**ctx.__dict__, "respond_url": event.get("response_url", "")})
        try:
            if kind == "command":
                engine.handle_command(req, event)
            else:
                engine.handle_action(req, event)
        except Exception as exc:
            engine.log("worker_error", kind=kind, user=event.get("user"), error=type(exc).__name__, detail=str(exc))
            req.reply("Something went wrong handling that. An admin has been told; `/gpu status` shows where things stand.")
            req.alert_admins(f"Dev-box worker error for {event.get('user')}: {type(exc).__name__}: {exc}")
        return {"handled": kind}
    print(json.dumps({"event": "ignored", "keys": sorted(event)}))
    return {"handled": None}
