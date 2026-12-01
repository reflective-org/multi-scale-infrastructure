"""Every message the service sends, in one place so the wording stays consistent."""

from __future__ import annotations

import json
import time

from .config import Size


def hhmm(t: float) -> str:
    return time.strftime("%H:%M UTC", time.gmtime(t))


def duration(seconds: float) -> str:
    m = max(0, int(seconds // 60))
    return f"{m // 60}h{m % 60:02d}m" if m >= 60 else f"{m}m"


def cost(seconds: float, size: Size | None) -> str:
    if size is None:
        return "unknown"
    return f"${seconds / 3600 * size.hourly_usd:,.2f}"


def size_label(size: Size | None, instance_type: str = "") -> str:
    if size is None:
        return instance_type or "unknown size"
    return f"{size.gpus} ({size.instance_type})"


def button(text: str, action_id: str, value: dict, style: str | None = None) -> dict:
    b = {"type": "button", "text": {"type": "plain_text", "text": text}, "action_id": action_id, "value": json.dumps(value)}
    if style:
        b["style"] = style
    return b


def with_buttons(text: str, buttons: list[dict]) -> list[dict]:
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": text}},
        {"type": "actions", "elements": buttons},
    ]


def ready(username: str, size: Size | None, az: str, instance_id: str, region: str) -> str:
    rate = f"${size.hourly_usd:,.2f}/hour" if size else "the on-demand rate"
    return (
        f":white_check_mark: Your {size_label(size)} box is ready in {az} (`{instance_id}`).\n"
        "Connect: `ssh devbox`, or VS Code → Remote-SSH → `devbox`. "
        f"First time? Run `scripts/devbox-ssh-config.sh {username} --region {region}` and add its output to `~/.ssh/config`.\n"
        "Your home directory persists. `~/scratch` is fast local NVMe and is erased when the box stops. "
        "Canned data copies to `/opt/dlami/nvme/canned` in the background.\n"
        f"It bills {rate} until you run `/gpu down`."
    )
