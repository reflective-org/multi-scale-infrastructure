"""Parses the text after ``/gpu``. Pure: no I/O."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass

RESERVATION_RE = re.compile(r"^cr-[0-9a-f]{8,17}$")
# With should_escape on (slack-app-manifest.yaml), a mention arrives as
# <@U012ABC> or <@U012ABC|name>.
MENTION_RE = re.compile(r"^<@([UW][A-Z0-9]+)(?:\|[^>]*)?>$")


@dataclass(frozen=True)
class Command:
    name: str  # help | up | down | status | status_all | error
    size: str | None = None
    reservation_id: str | None = None
    target_slack_id: str | None = None
    error: str | None = None

    def to_dict(self) -> dict:
        return {k: v for k, v in asdict(self).items() if v is not None}

    @classmethod
    def from_dict(cls, d: dict) -> Command:
        return cls(**d)


def usage(sizes: dict, default_size: str) -> str:
    names = ", ".join(f"`{n}`" + (" (default)" if n == default_size else "") for n in sizes)
    return (
        "*Dev box commands*\n"
        "`/gpu up [size]` start your box. Sizes: " + names + "\n"
        "`/gpu up block <cr-id>` start in a capacity block an admin bought\n"
        "`/gpu down` stop your box (your home directory is kept)\n"
        "`/gpu status` your session, uptime and cost so far\n"
        "Admins: `/gpu status all`, `/gpu down @someone`"
    )


def parse(text: str, sizes: dict, default_size: str) -> Command:
    words = (text or "").strip().split()
    if not words or words[0].lower() == "help":
        return Command("help")
    verb, args = words[0].lower(), words[1:]

    if verb == "up":
        if not args:
            return Command("up", size=default_size)
        if args[0].lower() == "block":
            if len(args) != 2 or not RESERVATION_RE.match(args[1]):
                return Command("error", error="Usage: `/gpu up block <cr-id>` with the capacity reservation ID, e.g. cr-0123456789abcdef0.")
            return Command("up", reservation_id=args[1])
        if len(args) == 1 and args[0].lower() in sizes:
            return Command("up", size=args[0].lower())
        return Command("error", error=f"Unknown size `{' '.join(args)}`. Sizes: " + ", ".join(f"`{n}`" for n in sizes) + ".")

    if verb == "down":
        if not args:
            return Command("down")
        if len(args) == 1 and (m := MENTION_RE.match(args[0])):
            return Command("down", target_slack_id=m.group(1))
        return Command("error", error="Usage: `/gpu down`, or for admins `/gpu down @someone`.")

    if verb == "status":
        if not args:
            return Command("status")
        if len(args) == 1 and args[0].lower() == "all":
            return Command("status_all")
        return Command("error", error="Usage: `/gpu status` or `/gpu status all`.")

    return Command("error", error=f"Unknown command `{verb}`.\n" + usage(sizes, default_size))
