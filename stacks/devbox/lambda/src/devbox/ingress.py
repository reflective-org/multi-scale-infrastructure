"""Public entry point behind the Lambda Function URL.

Everything Slack sends (slash commands and button clicks) lands here. This
function verifies the signature, checks the workspace, app and user, answers
within Slack's 3-second limit, and passes the work to the worker with an
asynchronous invoke. Its IAM role can do little else (iam_lambda.tf), which
limits what a signature bypass could reach.
"""

from __future__ import annotations

import base64
import json
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any

from . import commands, slack
from .config import Config
from .registry import Registry


@dataclass
class Deps:
    cfg: Config
    secrets: slack.SecretCache
    registry: Registry
    lambda_client: Any
    now: Any = time.time


_deps: Deps | None = None


def _default_deps() -> Deps:
    import boto3  # Lambda runtime's bundled boto3

    cfg = Config.from_env()
    return Deps(
        cfg=cfg,
        secrets=slack.SecretCache(boto3.client("secretsmanager"), cfg.secret_arn),
        registry=Registry(boto3.client("ssm"), cfg.registry_path),
        lambda_client=boto3.client("lambda"),
    )


def handler(event: dict, context: Any = None, deps: Deps | None = None) -> dict:
    global _deps
    try:
        if deps is None:
            if _deps is None:
                _deps = _default_deps()
            deps = _deps
        return _handle(event, deps)
    except Exception as exc:  # never a 5xx to Slack: it would retry
        print(json.dumps({"ingress_error": type(exc).__name__}))
        return _ephemeral("Something went wrong on our side. Try again, or ask an admin to check the dev-box logs.")


def _handle(event: dict, deps: Deps) -> dict:
    headers = slack.lower_headers(event.get("headers"))
    raw = event.get("body") or ""
    body = base64.b64decode(raw) if event.get("isBase64Encoded") else raw.encode()

    try:
        secret = deps.secrets.get()
    except Exception as exc:
        print(json.dumps({"ingress_error": "secret_unavailable", "type": type(exc).__name__}))
        return _ephemeral("The dev-box service is misconfigured (no Slack credentials). Ask an admin.")

    now = deps.now()
    if not slack.verify(secret.get("signing_secret", ""), headers, body, now):
        # Maybe the secret was rotated since this container loaded it.
        if not (deps.secrets.refresh() and slack.verify(deps.secrets.get().get("signing_secret", ""), headers, body, now)):
            return {"statusCode": 401, "body": "invalid signature"}

    # Slack retries when we're slow; the first delivery is already being handled.
    if headers.get("x-slack-retry-num"):
        return {"statusCode": 200, "body": ""}

    form = {k: v[0] for k, v in urllib.parse.parse_qs(body.decode(), keep_blank_values=True).items()}
    if "payload" in form:
        return _interaction(json.loads(form["payload"]), deps)
    return _slash_command(form, deps)


def _slash_command(form: dict, deps: Deps) -> dict:
    cfg = deps.cfg
    if form.get("team_id") != cfg.slack_team_id or form.get("api_app_id") != cfg.slack_app_id:
        return _ephemeral("This app isn't set up for this workspace.")

    who = deps.registry.by_slack_id(form.get("user_id", ""))
    if who is None:
        return _ephemeral("You're not registered for dev boxes yet. Ask an admin to add you.")

    cmd = commands.parse(form.get("text", ""), cfg.sizes, cfg.default_size)
    if cmd.name == "help":
        return _ephemeral(commands.usage(cfg.sizes, cfg.default_size))
    if cmd.name == "error":
        return _ephemeral(cmd.error or "Unknown command.")

    payload: dict = {
        "kind": "command",
        "user": who.username,
        "command": cmd.to_dict(),
        "response_url": form.get("response_url", ""),
    }
    if cmd.name == "status_all" and not who.admin:
        return _ephemeral("Only admins can see everyone's sessions.")
    if cmd.name == "down" and cmd.target_slack_id and cmd.target_slack_id != who.slack_user_id:
        if not who.admin:
            return _ephemeral("Only admins can stop someone else's box.")
        target = deps.registry.by_slack_id(cmd.target_slack_id)
        if target is None:
            return _ephemeral("That person isn't registered for dev boxes.")
        payload["target_user"] = target.username

    _invoke_worker(deps, payload)
    acks = {
        "up": "Starting your box…",
        "down": "Stopping…",
    }
    return _ephemeral(acks[cmd.name]) if cmd.name in acks else {"statusCode": 200, "body": ""}


def _interaction(p: dict, deps: Deps) -> dict:
    cfg = deps.cfg
    team = (p.get("team") or {}).get("id")
    if team != cfg.slack_team_id or p.get("api_app_id") != cfg.slack_app_id:
        return {"statusCode": 200, "body": ""}
    if p.get("type") != "block_actions" or not p.get("actions"):
        return {"statusCode": 200, "body": ""}

    who = deps.registry.by_slack_id((p.get("user") or {}).get("id", ""))
    if who is None:
        return {"statusCode": 200, "body": ""}

    action = p["actions"][0]
    try:
        value = json.loads(action.get("value") or "{}")
    except json.JSONDecodeError:
        value = {}
    _invoke_worker(
        deps,
        {
            "kind": "action",
            "user": who.username,
            "action": action.get("action_id", ""),
            "value": value,
            "response_url": p.get("response_url", ""),
        },
    )
    return {"statusCode": 200, "body": ""}


def _invoke_worker(deps: Deps, payload: dict) -> None:
    deps.lambda_client.invoke(
        FunctionName=deps.cfg.worker_function,
        InvocationType="Event",
        Payload=json.dumps(payload).encode(),
    )


def _ephemeral(text: str) -> dict:
    return {
        "statusCode": 200,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps({"response_type": "ephemeral", "text": text}),
    }
