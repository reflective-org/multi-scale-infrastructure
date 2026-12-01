"""The scheduled tick: cost safety and reconciliation.

Runs every few minutes (lambda.tf). For each session it:
  - reconciles against the instance's real state, so a lost EC2 event can't
    strand a session (launching, attaching, booting, terminating);
  - times out anything stuck (a launch that never started, a boot that never
    finished, an unanswered or failed zone move);
  - advances zone moves (snapshot -> restore -> launch);
  - marks boxes ready when their BootComplete metric arrives;
  - nudges idle boxes and terminates them after the grace period;
  - warns before, then enforces, the session time limit and capacity-block end.
Then it terminates stray dev-box instances no session owns, and deletes
volumes and move snapshots left behind by zone moves after their retention.
"""

from __future__ import annotations

from botocore.exceptions import ClientError

from . import engine
from . import messages as msg
from .ec2ops import SUPERSEDED_TAG, Instance, error_code, tags_of
from .engine import Ctx
from .state import (
    ATTACHING,
    BOOTING,
    IDLE,
    LAUNCHING,
    MOVE_OFFERED,
    MOVING,
    READY,
    TERMINATING,
    Conflict,
)

GONE = ("shutting-down", "terminated")
LAUNCH_VISIBILITY_S = 5 * 60


def tick(ctx: Ctx) -> None:
    instances = ctx.ec2.list_devbox_instances()
    items = ctx.sessions.all()
    for item in items:
        try:
            _session(ctx, item, instances)
        except Exception as exc:  # one bad row must not stop the others
            engine.log("tick_session_error", user=item.get("username"), error=type(exc).__name__, detail=str(exc))
    _reap(ctx, items, instances)
    _cleanup(ctx, items)


def _session(ctx: Ctx, item: dict, instances: dict[str, Instance]) -> None:
    st = item.get("state", IDLE)
    user = item["username"]
    now = ctx.now()
    age = now - item.get("state_since", now)
    iid = item.get("instance_id")
    inst = instances.get(iid) if iid else None
    if iid and inst is None:
        inst = ctx.ec2.describe_instance(iid)
        if inst is None and now - item.get("launched_at", 0) < LAUNCH_VISIBILITY_S:
            return  # just launched: EC2 may not list it yet; don't take NotFound for terminated

    if item.get("retire_volume_id") and item.get("home_volume_id"):
        engine.retag_after_move(ctx, user, item["home_volume_id"], item["retire_volume_id"])

    if st == MOVE_OFFERED:
        if now >= item.get("move_expires_at", 0):
            try:
                engine._to_idle(ctx, user, item, [MOVE_OFFERED], expect={"move_offer_id": item.get("move_offer_id")})
            except Conflict:
                return
            ctx.dm(user, "The zone-move offer expired. Nothing is running; `/gpu up` to try again.")
        return

    if st == MOVING:
        _advance_move(ctx, item)
        return

    if iid and (inst is None or inst.state in GONE):
        if inst is None or inst.state == "terminated":
            engine.on_terminated(ctx, user, item, inst)
        return

    if st == LAUNCHING:
        if not iid:
            if age > ctx.cfg.launch_timeout_minutes * 60:
                try:
                    engine._to_idle(ctx, user, item, [LAUNCHING])
                except Conflict:
                    return
                ctx.dm(user, ":x: Your launch never started. Nothing is running; try `/gpu up` again.")
                ctx.alert_admins(f"{user}'s launch stalled before RunInstances completed (worker crash or timeout?).")
        elif inst and inst.state == "running":
            engine.on_running(ctx, user, item)
        elif now - item.get("launched_at", now) > ctx.cfg.boot_timeout_minutes * 60:
            seen = inst.state if inst else "unknown"
            if engine.stop(ctx, user, item, reason="boot timeout"):
                ctx.alert_admins(f"{user}'s box {iid} was still {seen} after {ctx.cfg.boot_timeout_minutes} minutes; terminated.")
        return

    if st == ATTACHING:
        if age > ctx.cfg.attach_timeout_minutes * 60 and engine.stop(ctx, user, item, reason="attach timeout"):
            ctx.dm(user, ":x: Attaching your home volume took too long, so I stopped the box. Try `/gpu up` again.")
        return

    if st == BOOTING:
        if ctx.metrics.boot_complete(iid, item.get("launched_at", now), now):
            engine.on_ready(ctx, user, item)
        elif now - item.get("launched_at", now) > ctx.cfg.boot_timeout_minutes * 60:
            if engine.stop(ctx, user, item, reason="boot timeout"):
                ctx.alert_admins(
                    f"{user}'s box {iid} didn't finish booting in {ctx.cfg.boot_timeout_minutes} minutes; terminated. "
                    f"`aws ec2 get-console-output --instance-id {iid} --latest --output text`"
                )
        return

    if st == TERMINATING:
        if not iid:
            if age > ctx.cfg.launch_timeout_minutes * 60:
                try:
                    engine._to_idle(ctx, user, item, [TERMINATING])
                except Conflict:
                    pass
            return
        if age > ctx.cfg.terminate_timeout_minutes * 60:
            seen = inst.state if inst else "unknown"
            ctx.ec2.terminate(iid)
            if not item.get("terminate_alerted_at"):
                ctx.sessions.update(user, in_states=[TERMINATING], set={"terminate_alerted_at": int(now)}, expect={"instance_id": iid})
                ctx.alert_admins(f"{user}'s box {iid} is still {seen} {msg.duration(age)} after termination was requested.")
        return

    if st == READY:
        if _lifetime(ctx, item):
            return
        _idle(ctx, item)


# --- zone moves -----------------------------------------------------------------


def _advance_move(ctx: Ctx, item: dict) -> None:
    user = item["username"]
    now = ctx.now()
    sid = item["session_id"]
    if now - item.get("move_started_at", now) > ctx.cfg.move_timeout_minutes * 60:
        _fail_move(ctx, item, f"it didn't finish within {ctx.cfg.move_timeout_minutes} minutes")
        return

    snap = item.get("move_snapshot_id")
    if not snap:  # the click's invocation died between the transition and the snapshot
        snap = ctx.ec2.create_move_snapshot(item["home_volume_id"], user)
        ctx.sessions.update(user, in_states=[MOVING], set={"move_snapshot_id": snap}, expect={"session_id": sid, "move_snapshot_id": None})
        return
    snap_state = ctx.ec2.snapshot_state(snap)
    if snap_state == "error":
        _fail_move(ctx, item, "the snapshot failed")
        return
    if snap_state != "completed":
        return

    vol_id = item.get("move_volume_id")
    if not vol_id:
        home = ctx.ec2.describe_volume(item["home_volume_id"])
        size = int(home["Size"]) if home else int(ctx.registry.get(user).home_volume_gib)  # type: ignore[union-attr]
        vol_id = ctx.ec2.restore_volume(snap, item["move_target_az"], size, user)
        try:
            ctx.sessions.update(
                user, in_states=[MOVING], set={"move_volume_id": vol_id}, expect={"session_id": sid, "move_volume_id": None}
            )
        except Conflict:
            # An overlapping tick restored first; this copy is surplus.
            ctx.ec2.mark_superseded(vol_id, now)
        return
    vol = ctx.ec2.describe_volume(vol_id)
    if vol is None or vol.get("State") == "error":
        _fail_move(ctx, item, "restoring the volume failed")
        return
    if vol.get("State") != "available":
        return

    try:
        new = ctx.sessions.transition(
            user,
            from_states=[MOVING],
            to_state=LAUNCHING,
            now=now,
            set={"attempt": int(item.get("attempt", 1)) + 1},
            remove=["move_offer_id", "move_targets", "move_expires_at", "move_started_at", "move_volume_id", "move_snapshot_id"],
            expect={"session_id": sid, "move_volume_id": vol_id},
        )
    except Conflict:
        return
    engine.start_launch(ctx, user, new, item["move_target_az"], vol_id)


def _fail_move(ctx: Ctx, item: dict, why: str) -> None:
    user = item["username"]
    try:
        engine._to_idle(ctx, user, item, [MOVING])
    except Conflict:
        return
    ctx.dm(user, f":x: The zone move failed: {why}. Your home volume is unchanged in {item.get('home_az')}. Nothing is running.")
    ctx.alert_admins(f"Zone move for {user} failed: {why}.")


# --- lifetime and idle ----------------------------------------------------------


def _lifetime(ctx: Ctx, item: dict) -> bool:
    """Warns and enforces the session limit (and a capacity block's end). True if it stopped the box."""
    user = item["username"]
    now = ctx.now()
    limit = item.get("launched_at", now) + ctx.cfg.max_session_hours * 3600
    end, what = limit, f"the {ctx.cfg.max_session_hours}-hour session limit"
    if item.get("block_end") and item["block_end"] < limit:
        end, what = item["block_end"], "the end of its capacity block"

    if now >= end:
        # AWS ends capacity-block instances itself; the terminated event closes the session.
        return end == limit and engine.stop(ctx, user, item, reason="lifetime")
    for mins, flag in ((15, "warned_15"), (60, "warned_60")):
        if now >= end - mins * 60 and not item.get(flag):
            # The 15-minute warning also counts as the 60-minute one.
            stamp = {"warned_15": int(now), "warned_60": int(now)} if flag == "warned_15" else {"warned_60": int(now)}
            try:
                ctx.sessions.update(user, in_states=[READY], set=stamp, expect={"session_id": item["session_id"], flag: None})
            except Conflict:
                return False
            ctx.dm(
                user,
                f":hourglass: Your box stops at {msg.hhmm(end)} ({what}). Save your work to your home directory; "
                "`~/scratch` is erased. `/gpu up` again afterwards to keep going.",
            )
            return False
    return False


def _idle(ctx: Ctx, item: dict) -> None:
    user = item["username"]
    now = ctx.now()
    iid = item["instance_id"]
    sid = item["session_id"]
    cfg = ctx.cfg
    window = cfg.idle_minutes * 60
    series = ctx.metrics.activity(iid, now - window, now)

    latest = max((t for s in series.values() for t in s.timestamps), default=0)
    if now - item.get("ready_at", now) >= cfg.missing_metrics_minutes * 60 and now - latest > cfg.missing_metrics_minutes * 60:
        if not item.get("missing_alerted_at"):
            ctx.sessions.update(user, in_states=[READY], set={"missing_alerted_at": int(now)}, expect={"session_id": sid})
            ctx.alert_admins(
                f"No activity metrics from {user}'s box {iid} for {cfg.missing_metrics_minutes}+ minutes. "
                "It will not be idle-terminated until they return (check devbox-metrics.timer on the box)."
            )
        return
    if item.get("missing_alerted_at"):
        ctx.sessions.update(user, in_states=[READY], remove=["missing_alerted_at"], expect={"session_id": sid})

    if now - item.get("ready_at", now) < window:
        return
    gpu, cores, net = series["GPUUtilMax"], series["BusyCores"], series["NetworkMbps"]
    enough = len(gpu.values) >= 0.8 * cfg.idle_minutes
    idle = (
        enough
        and all(v < cfg.idle_gpu_pct for v in gpu.values)
        and all(v < cfg.idle_busy_cores for v in cores.values)
        and all(v < cfg.idle_network_mbps for v in net.values)
    )
    if not idle:
        if item.get("nudged_at"):
            try:
                ctx.sessions.update(
                    user, in_states=[READY], remove=["nudged_at"], expect={"session_id": sid, "nudged_at": item["nudged_at"]}
                )
            except Conflict:
                pass
        return
    if item.get("snooze_until", 0) > now:
        return

    nudged = item.get("nudged_at")
    if not nudged:
        # Deliver first, record second: the grace period only starts once the
        # owner has actually been told. A failed DM is retried next tick.
        if not _nudge(ctx, item, now):
            engine.log("nudge_undelivered", user=user, instance=iid)
            return
        try:
            ctx.sessions.update(user, in_states=[READY], set={"nudged_at": int(now)}, expect={"session_id": sid, "nudged_at": None})
        except Conflict:
            pass
        return
    if now - nudged >= cfg.idle_grace_minutes * 60:
        # Conditional on the same nudge: a Snooze click that landed first
        # removed nudged_at, so this fails and the box lives.
        if engine.stop(ctx, user, item, reason="idle", expect={"nudged_at": nudged}):
            engine.log("idle_terminated", user=user, instance=iid)


def _nudge(ctx: Ctx, item: dict, now: float) -> bool:
    cfg = ctx.cfg
    user = item["username"]
    left = cfg.max_snoozes - int(item.get("snoozes", 0))
    size = engine._size(ctx, item)
    text = (
        f":zzz: Your {msg.size_label(size)} box has been idle for {cfg.idle_minutes} minutes "
        f"(no GPU, CPU or network activity). It bills ${size.hourly_usd if size else 0:,.2f}/hour. "
        f"I'll terminate it at {msg.hhmm(now + cfg.idle_grace_minutes * 60)} unless you snooze. "
        "Your home directory is kept either way."
    )
    value = {"owner": user, "session": item["session_id"]}
    buttons = [msg.button("Terminate now", "terminate_now", value, style="danger")]
    if left > 0:
        buttons.insert(
            0,
            msg.button(
                f"Snooze {cfg.snooze_minutes // 60}h ({left} left)"
                if cfg.snooze_minutes % 60 == 0
                else f"Snooze {cfg.snooze_minutes}m ({left} left)",
                "snooze",
                value,
                style="primary",
            ),
        )
    else:
        text += " (No snoozes left this session.)"
    return ctx.dm(user, text, blocks=msg.with_buttons(text, buttons))


# --- strays and leftovers -----------------------------------------------------------


def _reap(ctx: Ctx, items: list[dict], instances: dict[str, Instance]) -> None:
    now = ctx.now()
    owned = {i.get("instance_id") for i in items if i.get("instance_id")}
    for inst in instances.values():
        if inst.state in GONE or inst.instance_id in owned:
            continue
        if now - inst.launch_time < ctx.cfg.reaper_grace_minutes * 60:
            continue  # a launch that hasn't recorded its instance ID yet
        ctx.ec2.terminate(inst.instance_id)
        ctx.alert_admins(f"Terminated stray dev box {inst.instance_id} (Owner={inst.tags.get('Owner', '?')}): no session owned it.")


def _cleanup(ctx: Ctx, items: list[dict]) -> None:
    now = ctx.now()
    keep_s = ctx.cfg.superseded_retention_days * 86400
    # Restored zone-move copies no row refers to (a crash between restoring and
    # recording it) are retired once any move would have timed out.
    referenced = {i.get(k) for i in items for k in ("home_volume_id", "launch_volume_id", "move_volume_id")}
    stale_s = (ctx.cfg.move_timeout_minutes + 60) * 60
    for v in ctx.ec2.list_pending_restores():
        created = v.get("CreateTime")
        if v["VolumeId"] not in referenced and created is not None and now - created.timestamp() > stale_s:
            ctx.ec2.mark_superseded(v["VolumeId"], now)
            engine.log("retired_unreferenced_restore", volume=v["VolumeId"])
    for v in ctx.ec2.list_superseded_volumes():
        try:
            at = int(tags_of(v).get(SUPERSEDED_TAG, "0"))
        except ValueError:
            continue
        if v.get("State") == "available" and at and now - at > keep_s:
            try:
                ctx.ec2.delete_volume(v["VolumeId"])
                engine.log("deleted_superseded_volume", volume=v["VolumeId"])
            except ClientError as exc:
                engine.log("delete_volume_failed", volume=v["VolumeId"], code=error_code(exc))
    for s in ctx.ec2.list_move_snapshots():
        start = s.get("StartTime")
        if start is not None and now - start.timestamp() > keep_s:
            try:
                ctx.ec2.delete_snapshot(s["SnapshotId"])
            except ClientError as exc:
                engine.log("delete_snapshot_failed", snapshot=s["SnapshotId"], code=error_code(exc))
