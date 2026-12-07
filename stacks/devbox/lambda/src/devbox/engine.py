"""The session engine: slash commands, button clicks and EC2 events.

Session lifecycle (each arrow is a conditional write in state.py):

    idle -> launching -> attaching -> booting -> ready -> terminating -> idle
              |  ^                                 ^
              |  '-- moving <- move_offered        '-- (tick: BootComplete seen)
              '-> move_offered (no capacity in the home zone, or a capacity
                  block in another zone)

The scheduled tick (watcher.py) reconciles anything an EC2 event missed, so
no single lost event strands a session.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from botocore.exceptions import ClientError

from . import messages as msg
from .commands import Command
from .config import Config, Size, quota_group
from .ec2ops import ALLOWED_BLOCK_TAG, Ec2, Instance, LaunchError, error_code, tags_of
from .metrics import Metrics
from .registry import Registry, Scientist
from .slack import SlackClient
from .state import (
    ATTACHING,
    BOOTING,
    IDLE,
    INSTANCE_STATES,
    LAUNCHING,
    MOVE_OFFERED,
    MOVING,
    READY,
    TERMINATING,
    Conflict,
    Sessions,
)

# Capacity-block instances are terminated this long before the block's end.
BLOCK_END_MARGIN_S = 30 * 60
BLOCK_MIN_REMAINING_S = 60 * 60


@dataclass
class Ctx:
    cfg: Config
    sessions: Sessions
    ec2: Ec2
    registry: Registry
    slack: SlackClient
    metrics: Metrics
    now: Callable[[], float]
    respond_url: str = ""

    def reply(self, text: str, blocks: list | None = None, replace: bool = False) -> None:
        """Answers the slash command or click that started this invocation."""
        if self.respond_url:
            self.slack.respond(self.respond_url, text, blocks=blocks, replace_original=replace)

    def dm(self, username: str, text: str, blocks: list | None = None) -> bool:
        who = self.registry.get(username)
        return who is not None and self.slack.dm(who.slack_user_id, text, blocks=blocks)

    def tell(self, username: str, text: str, blocks: list | None = None) -> None:
        """Reply in place when answering the scientist; otherwise DM them."""
        if self.respond_url:
            self.reply(text, blocks=blocks)
        else:
            self.dm(username, text, blocks=blocks)

    def alert_admins(self, text: str) -> None:
        for admin in self.registry.admins():
            self.slack.dm(admin.slack_user_id, ":rotating_light: " + text)


class HomeVolumeProblem(Exception):
    def __init__(self, user_text: str, admin_text: str | None = None):
        super().__init__(user_text)
        self.user_text = user_text
        self.admin_text = admin_text


def _size(ctx: Ctx, item: dict) -> Size | None:
    return ctx.cfg.sizes.get(item.get("size", "")) or ctx.cfg.size_for_type(item.get("instance_type", ""))


def describe_state(ctx: Ctx, item: dict) -> str:
    st = item.get("state", IDLE)
    return {
        LAUNCHING: "starting",
        ATTACHING: "attaching your home volume",
        BOOTING: "booting",
        READY: "running",
        TERMINATING: "shutting down",
        MOVE_OFFERED: "waiting for you to answer a zone-move offer",
        MOVING: "moving your home volume to another zone",
    }.get(st, "idle")


# =============================================================================
# Slash commands
# =============================================================================


def handle_command(ctx: Ctx, payload: dict) -> None:
    cmd = Command.from_dict(payload["command"])
    user = payload["user"]
    if cmd.name == "up":
        up(ctx, user, size_name=cmd.size, reservation_id=cmd.reservation_id)
    elif cmd.name == "down":
        down(ctx, payload.get("target_user") or user, by=user)
    elif cmd.name == "status":
        ctx.reply(status_text(ctx, ctx.sessions.get(user)))
    elif cmd.name == "status_all":
        ctx.reply(status_all_text(ctx))


def up(ctx: Ctx, user: str, *, size_name: str | None = None, reservation_id: str | None = None) -> None:
    sci = ctx.registry.get(user)
    if sci is None:
        ctx.reply("You're not registered for dev boxes.")
        return
    now = ctx.now()

    current = ctx.sessions.get(user)
    if current.get("state", IDLE) != IDLE:
        ctx.reply(_busy_text(ctx, current))
        return

    fields: dict[str, Any] = {"session_id": uuid.uuid4().hex, "attempt": 1}
    block_az = None
    if reservation_id:
        checked = _check_block(ctx, reservation_id, now)
        if isinstance(checked, str):
            ctx.reply(checked)
            return
        size, block_az, block_end = checked
        fields.update(reservation_id=reservation_id, block_end=int(block_end))
    else:
        size = ctx.cfg.size(size_name)
        if size is None:
            ctx.reply(f"Unknown size `{size_name}`.")
            return
    fields.update(size=size.name, instance_type=size.instance_type)

    try:
        item = ctx.sessions.transition(user, from_states=[IDLE], to_state=LAUNCHING, now=now, set=fields)
    except Conflict as c:
        ctx.reply(_busy_text(ctx, c.current))
        return

    try:
        volume_id, home_az = ensure_home(ctx, sci, item)
    except HomeVolumeProblem as p:
        _to_idle(ctx, user, item, [LAUNCHING])
        ctx.reply(p.user_text)
        if p.admin_text:
            ctx.alert_admins(p.admin_text)
        return

    if block_az and block_az != home_az:
        offer_move(ctx, user, item, [block_az], reason="block")
        return
    start_launch(ctx, user, item, home_az, volume_id)


def _busy_text(ctx: Ctx, item: dict) -> str:
    st = item.get("state", IDLE)
    if st == TERMINATING:
        return "Your last box is still shutting down. Try again in a minute or two."
    if st == MOVE_OFFERED:
        return "You have an open zone-move offer. Answer it in your DMs, or `/gpu down` to cancel it."
    return f"You already have a session ({describe_state(ctx, item)}). `/gpu status` for details."


def _check_block(ctx: Ctx, reservation_id: str, now: float) -> str | tuple[Size, str, float]:
    cr = ctx.ec2.describe_reservation(reservation_id)
    if cr is None:
        return f"Capacity reservation `{reservation_id}` doesn't exist in this account and region."
    if tags_of(cr).get(ALLOWED_BLOCK_TAG) != "true":
        return (
            f"`{reservation_id}` isn't opened to dev boxes. An admin can allow it by tagging it "
            f"`{ALLOWED_BLOCK_TAG}=true` (this protects blocks bought for training runs)."
        )
    if cr.get("State") != "active":
        return f"`{reservation_id}` is {cr.get('State', 'not active')}; it can be used once it's active."
    size = ctx.cfg.size_for_type(cr.get("InstanceType", ""))
    if size is None:
        return f"`{reservation_id}` is for {cr.get('InstanceType')}, which isn't a dev-box size."
    az = cr.get("AvailabilityZone", "")
    if az not in ctx.cfg.subnets_by_az:
        return f"`{reservation_id}` is in {az}, where the dev boxes have no subnet."
    end = cr.get("EndDate")
    end_ts = (end.timestamp() if isinstance(end, datetime) else float(end)) - BLOCK_END_MARGIN_S if end else 0
    if end_ts and end_ts - now < BLOCK_MIN_REMAINING_S:
        return f"`{reservation_id}` ends at {msg.hhmm(end_ts)}, less than an hour from now."
    return size, az, end_ts


def ensure_home(ctx: Ctx, sci: Scientist, item: dict) -> tuple[str, str]:
    """Returns (volume_id, az) of the scientist's home volume, creating it on first use.

    A row that lost its volume ID adopts the existing volume by tag instead of
    creating an empty one beside it.
    """
    user = sci.username
    vol_id = item.get("home_volume_id")
    if vol_id:
        vol = ctx.ec2.describe_volume(vol_id)
        if vol is None:
            raise HomeVolumeProblem(
                "Your home volume is missing. An admin has been told; nothing was launched.",
                f"{user}'s home volume {vol_id} no longer exists. Restore it from a snapshot (docs/devbox.md) and update their row.",
            )
    else:
        found = ctx.ec2.find_home_volumes(user)
        if len(found) > 1:
            raise HomeVolumeProblem(
                "You have more than one home volume, so I can't tell which to use. An admin has been told.",
                f"{user} has {len(found)} volumes tagged {user}/devbox:home=true: "
                + ", ".join(v["VolumeId"] for v in found)
                + ". Retag all but one (docs/devbox.md).",
            )
        if found:
            vol = found[0]
        else:
            if sci.preferred_az not in ctx.cfg.subnets_by_az:
                raise HomeVolumeProblem(
                    "Your preferred zone has no dev-box subnet. An admin has been told.",
                    f"{user}'s preferred_az {sci.preferred_az} is not in subnet_azs.",
                )
            new_id = ctx.ec2.create_home_volume(user, sci.preferred_az, sci.home_volume_gib)
            vol = {"VolumeId": new_id, "AvailabilityZone": sci.preferred_az, "State": "creating"}
        ctx.sessions.update(
            user,
            in_states=[LAUNCHING],
            set={"home_volume_id": vol["VolumeId"], "home_az": vol["AvailabilityZone"]},
            expect={"session_id": item["session_id"]},
        )
        item["home_volume_id"], item["home_az"] = vol["VolumeId"], vol["AvailabilityZone"]

    if vol.get("State") == "in-use":
        raise HomeVolumeProblem("Your home volume is still attached to your last box. Try again in a minute.")
    if vol.get("State") == "creating" and not ctx.ec2.wait_volume_available(vol["VolumeId"]):
        # The volume ID is recorded, so the next `/gpu up` picks it up.
        raise HomeVolumeProblem("Your home volume is still being created. Try `/gpu up` again in a minute.")
    return vol["VolumeId"], vol["AvailabilityZone"]


def start_launch(ctx: Ctx, user: str, item: dict, az: str, volume_id: str) -> None:
    """RunInstances for a row already in ``launching``. Reports failures by cause."""
    sid = item["session_id"]
    size = _size(ctx, item)
    try:
        item = ctx.sessions.update(
            user, in_states=[LAUNCHING], set={"launch_az": az, "launch_volume_id": volume_id}, expect={"session_id": sid}
        )
    except Conflict:
        return
    try:
        iid = ctx.ec2.run_instance(
            username=user,
            session_id=sid,
            attempt=int(item.get("attempt", 1)),
            instance_type=item["instance_type"],
            az=az,
            volume_id=volume_id,
            reservation_id=item.get("reservation_id"),
        )
    except LaunchError as e:
        _launch_failed(ctx, user, item, az, volume_id, e)
        return

    now = ctx.now()
    try:
        ctx.sessions.update(user, in_states=[LAUNCHING], set={"instance_id": iid, "launched_at": int(now)}, expect={"session_id": sid})
    except Conflict as c:
        # `/gpu down` won the race while RunInstances was in flight.
        ctx.ec2.terminate(iid)
        if c.current.get("state") == TERMINATING and c.current.get("session_id") == sid:
            try:
                ctx.sessions.update(user, in_states=[TERMINATING], set={"instance_id": iid}, expect={"session_id": sid})
            except Conflict:
                pass
        return
    ctx.tell(
        user,
        f"Launching {msg.size_label(size)} in {az}. I'll message you when it's ready, usually in 5-10 minutes.",
    )


def _launch_failed(ctx: Ctx, user: str, item: dict, az: str, volume_id: str, e: LaunchError) -> None:
    size = _size(ctx, item)
    moving = volume_id != item.get("home_volume_id")

    if e.kind == "ice" and not moving and not item.get("reservation_id"):
        others = sorted(ctx.ec2.offering_azs(item["instance_type"]) - {az})
        if others:
            offer_move(ctx, user, item, others, reason="ice")
            return

    try:
        _to_idle(ctx, user, item, [LAUNCHING])
    except Conflict:
        return  # `/gpu down` (or another invocation) already moved the session on

    if e.kind == "ice":
        if moving:
            text = (
                f"The move to {az} didn't work out: AWS has no {msg.size_label(size)} capacity there either. "
                f"Your home is unchanged in {item.get('home_az')}."
            )
        else:
            text = (
                f"AWS has no {msg.size_label(size)} capacity in {az}, and no other dev-box zone offers it, right now. "
                "Try again later or another size. Your home volume is unchanged."
            )
    elif e.kind == "quota":
        # Each instance family group has its own vCPU quota, so only sessions in
        # the same group are holding what this launch needed.
        group = quota_group(item.get("instance_type", ""))
        holders = [
            f"{s['username']} ({msg.size_label(_size(ctx, s))})"
            for s in ctx.sessions.all()
            if s.get("state") in INSTANCE_STATES and s.get("username") != user and quota_group(s.get("instance_type", "")) == group
        ]
        if holders:
            text = f"The account's On-Demand {group} quota is in use: " + ", ".join(holders) + ". Try another size, or ask an admin."
        else:
            text = (
                f"The account's On-Demand {group} quota is too small for {msg.size_label(size)} right now "
                f"(it counts vCPUs across every {group}-family instance in the region, not just dev boxes). "
                "Try another size, or ask an admin."
            )
        sizes = ctx.cfg.sizes.values()
        smaller = sorted(
            (s for s in sizes if size and quota_group(s.instance_type) == group and s.hourly_usd < size.hourly_usd),
            key=lambda s: -s.hourly_usd,
        )
        elsewhere = sorted((s for s in sizes if quota_group(s.instance_type) != group), key=lambda s: s.hourly_usd)
        if smaller:
            text += " For example `/gpu up " + smaller[0].name + "`."
        elif elsewhere:
            pick = elsewhere[0]
            text += f" For example `/gpu up {pick.name}` ({pick.gpus}), which uses the separate {quota_group(pick.instance_type)} quota."
    elif e.kind == "unsupported":
        others = [n for n, s in ctx.cfg.sizes.items() if size is None or s.name != size.name]
        text = f"{msg.size_label(size)} isn't offered in {az}." + (" Try `/gpu up " + others[0] + "`." if others else "")
    else:
        text = f"The launch failed ({e.code}). Nothing is running. An admin has been told."
        ctx.alert_admins(f"Launch for {user} failed with {e.code}: {e.message}")
    ctx.tell(user, ":x: " + text)


def offer_move(ctx: Ctx, user: str, item: dict, targets: list[str], reason: str) -> None:
    now = ctx.now()
    offer = uuid.uuid4().hex
    try:
        ctx.sessions.transition(
            user,
            from_states=[LAUNCHING],
            to_state=MOVE_OFFERED,
            now=now,
            set={
                "move_offer_id": offer,
                "move_targets": targets,
                "move_reason": reason,
                "move_expires_at": int(now + ctx.cfg.move_offer_minutes * 60),
            },
            expect={"session_id": item["session_id"]},
        )
    except Conflict:
        return
    size = _size(ctx, item)
    home_az = item.get("home_az", "?")
    why = (
        f"AWS has no {msg.size_label(size)} capacity in {home_az}, your home volume's zone, right now."
        if reason == "ice"
        else f"Capacity block `{item.get('reservation_id')}` is in {targets[0]}, but your home volume is in {home_az}."
    )
    text = (
        f"{why}\n"
        "I can move your home volume: snapshot it, restore it in the new zone and launch there. "
        "That takes roughly 10-30 minutes depending on how much is on it. Your current volume stays "
        f"your home until the new box is running, and is kept {ctx.cfg.superseded_retention_days} days after.\n"
        f"This offer expires at {msg.hhmm(now + ctx.cfg.move_offer_minutes * 60)}."
    )
    buttons = [msg.button(f"Move to {az}", "move", {"owner": user, "offer": offer, "az": az}, style="primary") for az in targets[:3]] + [
        msg.button("Cancel", "cancel_move", {"owner": user, "offer": offer})
    ]
    ctx.dm(user, text, blocks=msg.with_buttons(text, buttons))
    if ctx.respond_url:
        ctx.reply("No capacity in your home zone. I sent you a DM with options.")


# =============================================================================
# Stopping and status
# =============================================================================


def down(ctx: Ctx, user: str, *, by: str) -> None:
    item = ctx.sessions.get(user)
    st = item.get("state", IDLE)
    whose = "Your" if user == by else f"{user}'s"
    if st == IDLE:
        ctx.reply("No box is running." if user == by else f"{user} has no box running.")
        return
    if st == MOVE_OFFERED:
        try:
            _to_idle(ctx, user, item, [MOVE_OFFERED])
        except Conflict:
            pass
        ctx.reply("Cancelled the zone-move offer. Nothing is running.")
        return
    if st == MOVING:
        ctx.reply(f"{whose} home volume is being moved to another zone; it can't be stopped mid-copy. Try again when the box is up.")
        return
    if st == TERMINATING:
        ctx.reply(f"{whose} box is already shutting down.")
        return
    stop(ctx, user, item, reason="down" if user == by else f"stopped by {by}")
    ctx.reply(f"Stopping {whose.lower()} box. The home volume is kept; `~/scratch` is erased.")
    if user != by:
        ctx.dm(user, f"{by} stopped your dev box. Your home volume is kept.")


def stop(ctx: Ctx, user: str, item: dict, *, reason: str, expect: dict | None = None) -> bool:
    """Moves an active session to terminating and terminates its instance."""
    try:
        new = ctx.sessions.transition(
            user,
            from_states=[LAUNCHING, ATTACHING, BOOTING, READY],
            to_state=TERMINATING,
            now=ctx.now(),
            set={"end_reason": reason},
            expect={"session_id": item["session_id"], **(expect or {})},
        )
    except Conflict:
        return False
    if new.get("instance_id"):
        ctx.ec2.terminate(new["instance_id"])
    return True


def status_text(ctx: Ctx, item: dict) -> str:
    st = item.get("state", IDLE)
    home = item.get("home_volume_id")
    home_line = f"Home volume `{home}` in {item.get('home_az')}." if home else "No home volume yet: it's created on your first `/gpu up`."
    if st == IDLE:
        return "No box running. " + home_line
    now = ctx.now()
    size = _size(ctx, item)
    parts = [f"*{describe_state(ctx, item).capitalize()}*: {msg.size_label(size, item.get('instance_type', ''))}"]
    if item.get("launch_az"):
        parts.append(f"in {item['launch_az']}")
    if item.get("instance_id"):
        parts.append(f"`{item['instance_id']}`")
    lines = [" ".join(parts)]
    if item.get("launched_at"):
        up_s = now - item["launched_at"]
        lines.append(f"Up {msg.duration(up_s)}, about {msg.cost(up_s, size)} so far.")
    if item.get("snooze_until", 0) > now:
        lines.append(f"Idle shutdown snoozed until {msg.hhmm(item['snooze_until'])}.")
    elif item.get("nudged_at"):
        lines.append("Idle: I've sent you a nudge.")
    if item.get("reservation_id"):
        lines.append(f"Capacity block `{item['reservation_id']}`, ends {msg.hhmm(item.get('block_end', 0))}.")
    lines.append(home_line)
    return "\n".join(lines)


def status_all_text(ctx: Ctx) -> str:
    now = ctx.now()
    rows = []
    total = 0.0
    for item in sorted(ctx.sessions.all(), key=lambda i: i["username"]):
        if item.get("state", IDLE) == IDLE:
            continue
        size = _size(ctx, item)
        up_s = now - item["launched_at"] if item.get("launched_at") else 0
        if size and up_s:
            total += up_s / 3600 * size.hourly_usd
        rows.append(
            f"• {item['username']}: {describe_state(ctx, item)}, {msg.size_label(size, item.get('instance_type', ''))}"
            + (f", up {msg.duration(up_s)} ({msg.cost(up_s, size)})" if up_s else "")
        )
    if not rows:
        return "No sessions."
    return f"{len(rows)} session(s), about ${total:,.2f} so far:\n" + "\n".join(rows)


# =============================================================================
# Button clicks
# =============================================================================


def handle_action(ctx: Ctx, payload: dict) -> None:
    clicker = payload["user"]
    value = payload.get("value") or {}
    owner = value.get("owner", "")
    who = ctx.registry.get(clicker)
    if not owner or (clicker != owner and not (who and who.admin)):
        ctx.reply("That button belongs to someone else's session.")
        return
    action = payload.get("action")
    if action == "move":
        _click_move(ctx, owner, value)
    elif action == "cancel_move":
        _click_cancel_move(ctx, owner, value)
    elif action == "snooze":
        _click_snooze(ctx, owner, value)
    elif action == "terminate_now":
        _click_terminate(ctx, owner, value, by=clicker)


def _click_move(ctx: Ctx, user: str, value: dict) -> None:
    now = ctx.now()
    item = ctx.sessions.get(user)
    target = value.get("az", "")
    if target not in (item.get("move_targets") or []):
        ctx.reply("This offer has expired or was already answered.", replace=True)
        return
    try:
        item = ctx.sessions.transition(
            user,
            from_states=[MOVE_OFFERED],
            to_state=MOVING,
            now=now,
            set={"move_target_az": target, "move_started_at": int(now)},
            expect={"move_offer_id": value.get("offer"), "move_expires_at": (">", int(now))},
        )
    except Conflict:
        ctx.reply("This offer has expired or was already answered.", replace=True)
        return
    snap = ctx.ec2.create_move_snapshot(item["home_volume_id"], user)
    ctx.sessions.update(user, in_states=[MOVING], set={"move_snapshot_id": snap}, expect={"session_id": item["session_id"]})
    ctx.reply(f"Moving your home volume to {target}. I'll message you when the new box is ready.", replace=True)


def _click_cancel_move(ctx: Ctx, user: str, value: dict) -> None:
    item = ctx.sessions.get(user)
    try:
        _to_idle(ctx, user, item, [MOVE_OFFERED], expect={"move_offer_id": value.get("offer")})
    except Conflict:
        ctx.reply("This offer has expired or was already answered.", replace=True)
        return
    ctx.reply("Cancelled. Nothing is running; your home volume is unchanged.", replace=True)


def _click_snooze(ctx: Ctx, user: str, value: dict) -> None:
    now = ctx.now()
    item = ctx.sessions.get(user)
    if item.get("session_id") != value.get("session") or item.get("state") != READY:
        ctx.reply("That box is no longer running.", replace=True)
        return
    used = int(item.get("snoozes", 0))
    if used >= ctx.cfg.max_snoozes:
        ctx.reply(f"Snooze limit reached ({ctx.cfg.max_snoozes} per session). `/gpu down` and `/gpu up` to start fresh.", replace=True)
        return
    until = int(now + ctx.cfg.snooze_minutes * 60)
    try:
        ctx.sessions.update(
            user,
            in_states=[READY],
            set={"snoozes": used + 1, "snooze_until": until},
            remove=["nudged_at"],
            expect={"session_id": value.get("session"), "snoozes": ("<", ctx.cfg.max_snoozes)},
        )
    except Conflict as c:
        if c.current.get("state") == TERMINATING:
            ctx.reply("Too late: the box is already shutting down.", replace=True)
        else:
            ctx.reply(f"Snooze limit reached ({ctx.cfg.max_snoozes} per session).", replace=True)
        return
    ctx.reply(f"Snoozed until {msg.hhmm(until)} ({used + 1} of {ctx.cfg.max_snoozes}).", replace=True)


def _click_terminate(ctx: Ctx, user: str, value: dict, by: str) -> None:
    item = ctx.sessions.get(user)
    if item.get("session_id") != value.get("session") or not stop(ctx, user, item, reason="terminate button"):
        ctx.reply("That box is already stopped or stopping.", replace=True)
        return
    ctx.reply("Stopping the box. The home volume is kept.", replace=True)


# =============================================================================
# EC2 events (also called by the tick when an event was missed)
# =============================================================================


def handle_ec2_event(ctx: Ctx, event: dict) -> None:
    detail = event.get("detail") or {}
    iid, st = detail.get("instance-id"), detail.get("state")
    if not iid or st not in ("running", "terminated"):
        return
    inst = ctx.ec2.describe_instance(iid)
    if inst is None or inst.tags.get("Stack") != "devbox":
        return
    owner = inst.tags.get("Owner", "")
    item = ctx.sessions.get(owner)
    if item.get("instance_id") != iid:
        return  # not (or no longer) a live session's box; the reaper handles strays
    if st == "running":
        on_running(ctx, owner, item)
    else:
        on_terminated(ctx, owner, item, inst)


def on_running(ctx: Ctx, user: str, item: dict) -> None:
    iid = item["instance_id"]
    try:
        ctx.sessions.transition(user, from_states=[LAUNCHING], to_state=ATTACHING, now=ctx.now(), expect={"instance_id": iid})
    except Conflict:
        return  # someone else is handling it
    try:
        ctx.ec2.attach(iid, item["launch_volume_id"])
    except ClientError as exc:
        code = error_code(exc)
        if stop(ctx, user, item, reason=f"attach failed: {code}", expect={"instance_id": iid}):
            ctx.dm(user, f":x: I couldn't attach your home volume ({code}), so I stopped the box. Try `/gpu up` again in a minute.")
        return
    try:
        ctx.sessions.transition(user, from_states=[ATTACHING], to_state=BOOTING, now=ctx.now(), expect={"instance_id": iid})
    except Conflict:
        pass


def on_ready(ctx: Ctx, user: str, item: dict) -> None:
    """BootComplete seen. If this launch was a zone move, the new volume becomes home now."""
    now = ctx.now()
    fields: dict[str, Any] = {"ready_at": int(now)}
    moved_from = None
    if item.get("launch_volume_id") and item["launch_volume_id"] != item.get("home_volume_id"):
        moved_from = item.get("home_volume_id")
        fields.update(home_volume_id=item["launch_volume_id"], home_az=item["launch_az"])
    if moved_from:
        fields["retire_volume_id"] = moved_from
    try:
        ctx.sessions.transition(
            user, from_states=[BOOTING], to_state=READY, now=now, set=fields, expect={"instance_id": item["instance_id"]}
        )
    except Conflict:
        return
    if moved_from:
        try:
            retag_after_move(ctx, user, item["launch_volume_id"], moved_from)
        except Exception as exc:  # the tick retries while retire_volume_id is set
            log("retag_after_move_failed", user=user, error=type(exc).__name__)
    text = msg.ready(user, _size(ctx, item), item["launch_az"], item["instance_id"], ctx.cfg.region)
    if moved_from:
        text += f"\nYour home now lives in {item['launch_az']}. The old volume is kept {ctx.cfg.superseded_retention_days} days."
    ctx.dm(user, text)


def on_terminated(ctx: Ctx, user: str, item: dict, inst: Instance | None) -> None:
    prior = item.get("state", IDLE)
    if prior not in INSTANCE_STATES:
        return
    now = ctx.now()
    try:
        _to_idle(ctx, user, item, [prior], expect={"instance_id": item["instance_id"]})
    except Conflict:
        return

    size = _size(ctx, item)
    up_s = now - item["launched_at"] if item.get("launched_at") else 0
    spent = f" It ran {msg.duration(up_s)} (about {msg.cost(up_s, size)})." if up_s else ""
    reason = inst.state_reason if inst else ""
    if prior == TERMINATING:
        why = item.get("end_reason", "")
        lead = {
            "idle": "Your idle box was terminated.",
            "lifetime": "Your box reached the session time limit and was terminated.",
            "boot timeout": "Your box never finished booting, so I terminated it.",
        }.get(why, "Your box is stopped.")
        ctx.dm(user, f"{lead}{spent} Your home volume is kept; `~/scratch` was erased.")
    elif prior == BOOTING:
        ctx.dm(
            user,
            ":x: Your box failed to boot (its home volume didn't mount or setup failed) and shut itself down. "
            "Your home volume was not changed. An admin has been told.",
        )
        ctx.alert_admins(
            f"{user}'s box {item['instance_id']} failed to boot. "
            f"`aws ec2 get-console-output --instance-id {item['instance_id']} --latest --output text`"
        )
    elif prior in (LAUNCHING, ATTACHING):
        ice = "InsufficientInstanceCapacity" in reason
        ctx.dm(
            user,
            ":x: "
            + (
                "AWS ran out of capacity while starting your box."
                if ice
                else f"Your box stopped before it was ready ({reason or 'no reason given'})."
            )
            + " Nothing is running; try `/gpu up` again.",
        )
    else:  # READY: shut down from inside, or terminated outside the service
        ctx.dm(user, f"Your box terminated ({reason or 'shut down from inside'}).{spent} Your home volume is kept.")


def _to_idle(ctx: Ctx, user: str, item: dict, from_states: list[str], expect: dict | None = None) -> dict:
    """Ends the session. Any volume restored for a zone move that didn't become
    home is retired here, read from the row as it was at this very write, so
    no path back to idle can strand a copy of someone's home."""
    exp = dict(expect or {})
    if item.get("session_id"):
        exp.setdefault("session_id", item["session_id"])
    old = ctx.sessions.transition(user, from_states=from_states, to_state=IDLE, now=ctx.now(), expect=exp, return_old=True)
    home = old.get("home_volume_id")
    for vol in {old.get("launch_volume_id"), old.get("move_volume_id")} - {None, home}:
        try:
            ctx.ec2.mark_superseded(vol, ctx.now())
        except Exception as exc:  # the pending-restore sweep in the tick catches it later
            log("retire_failed", volume=vol, error=type(exc).__name__)
    return old


def retag_after_move(ctx: Ctx, user: str, new_home: str, old_home: str) -> None:
    """Tags a completed move: new volume home (daily snapshots), old one retired.
    Retried by the tick until it succeeds (the row keeps retire_volume_id)."""
    ctx.ec2.mark_home(new_home)
    ctx.ec2.mark_superseded(old_home, ctx.now())
    ctx.sessions.update(
        user,
        in_states=[IDLE, LAUNCHING, MOVE_OFFERED, MOVING, ATTACHING, BOOTING, READY, TERMINATING],
        remove=["retire_volume_id"],
        expect={"retire_volume_id": old_home},
    )


def log(event: str, **fields: Any) -> None:
    print(json.dumps({"event": event, **fields}, default=str))
