"""Session state in DynamoDB: one row per scientist, every change conditional.

The conditional writes are what make the service safe against double clicks,
Slack retries, duplicate EC2 events and the tick racing a button click: of two
callers attempting the same transition, exactly one succeeds and the other
gets ``Conflict`` with the row as it now stands.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

IDLE = "idle"
LAUNCHING = "launching"
MOVE_OFFERED = "move_offered"
MOVING = "moving"
ATTACHING = "attaching"
BOOTING = "booting"
READY = "ready"
TERMINATING = "terminating"

# States in which an instance may exist (or be about to).
INSTANCE_STATES = (LAUNCHING, ATTACHING, BOOTING, READY, TERMINATING)

# Per-session fields, cleared whenever a session ends. The home volume fields
# (home_volume_id, home_az) are not among them: they outlive sessions.
SESSION_FIELDS = (
    "session_id",
    "attempt",
    "size",
    "instance_type",
    "reservation_id",
    "block_end",
    "launch_az",
    "launch_volume_id",
    "instance_id",
    "launched_at",
    "ready_at",
    "nudged_at",
    "snoozes",
    "snooze_until",
    "missing_alerted_at",
    "warned_60",
    "warned_15",
    "terminate_alerted_at",
    "end_reason",
    "move_offer_id",
    "move_targets",
    "move_target_az",
    "move_reason",
    "move_expires_at",
    "move_started_at",
    "move_snapshot_id",
    "move_volume_id",
)


class Conflict(Exception):
    """The row was not in the expected state; ``current`` is what it is now."""

    def __init__(self, current: dict):
        super().__init__(current.get("state", IDLE))
        self.current = current


def _to_ddb(v: Any) -> Any:
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return Decimal(str(v))
    if isinstance(v, dict):
        return {k: _to_ddb(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_to_ddb(x) for x in v]
    return v


def _from_ddb(v: Any) -> Any:
    if isinstance(v, Decimal):
        return int(v) if v == v.to_integral_value() else float(v)
    if isinstance(v, dict):
        return {k: _from_ddb(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_from_ddb(x) for x in v]
    return v


class Sessions:
    def __init__(self, table):
        self._t = table

    def get(self, username: str) -> dict:
        item = self._t.get_item(Key={"username": username}, ConsistentRead=True).get("Item")
        if not item:
            return {"username": username, "state": IDLE}
        return _from_ddb(item)

    def all(self) -> list[dict]:
        items, kwargs = [], {"ConsistentRead": True}
        while True:
            page = self._t.scan(**kwargs)
            items.extend(_from_ddb(i) for i in page.get("Items", []))
            if "LastEvaluatedKey" not in page:
                return items
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    def transition(
        self,
        username: str,
        *,
        from_states: tuple[str, ...] | list[str],
        to_state: str,
        now: float,
        set: dict | None = None,
        remove: tuple[str, ...] | list[str] = (),
        expect: dict | None = None,
        return_old: bool = False,
    ) -> dict:
        """Moves the row from one of ``from_states`` to ``to_state``.

        ``expect`` adds conditions: ``{"field": value}`` for equality,
        ``{"field": None}`` for absent, ``{"field": ("<", n)}`` or
        ``(">", n)`` for comparisons. Returning to idle clears every session
        field unless the caller sets it. ``return_old`` returns the row as it
        was just before this write (atomically), instead of after.
        """
        fields = dict(set or {})
        fields["state"] = to_state
        fields["state_since"] = int(now)
        removing = list(remove)
        if to_state == IDLE:
            removing += [f for f in SESSION_FIELDS if f not in fields]
        return self._update(username, fields, removing, from_states, expect, return_old)

    def update(
        self,
        username: str,
        *,
        in_states: tuple[str, ...] | list[str],
        set: dict | None = None,
        remove: tuple[str, ...] | list[str] = (),
        expect: dict | None = None,
    ) -> dict:
        """Changes fields without changing state; same conditions as ``transition``."""
        return self._update(username, dict(set or {}), list(remove), in_states, expect)

    def _update(self, username, fields, removing, states, expect, return_old=False) -> dict:
        names: dict[str, str] = {"#state": "state"}
        values: dict[str, Any] = {}
        sets, conds = [], []

        for i, (k, v) in enumerate(fields.items()):
            names[f"#s{i}"] = k
            values[f":s{i}"] = _to_ddb(v)
            sets.append(f"#s{i} = :s{i}")
        rems = []
        for i, k in enumerate(dict.fromkeys(f for f in removing if f not in fields)):
            names[f"#r{i}"] = k
            rems.append(f"#r{i}")

        state_conds = []
        for i, s in enumerate(states):
            values[f":f{i}"] = s
            state_conds.append(f"#state = :f{i}")
        if IDLE in states:
            names["#pk"] = "username"
            state_conds.append("attribute_not_exists(#pk)")
        conds.append("(" + " OR ".join(state_conds) + ")")

        for i, (k, v) in enumerate((expect or {}).items()):
            names[f"#e{i}"] = k
            if v is None:
                conds.append(f"attribute_not_exists(#e{i})")
            elif isinstance(v, tuple):
                op, operand = v
                values[f":e{i}"] = _to_ddb(operand)
                conds.append(f"(attribute_not_exists(#e{i}) OR #e{i} {op} :e{i})" if op == "<" else f"#e{i} {op} :e{i}")
            else:
                values[f":e{i}"] = _to_ddb(v)
                conds.append(f"#e{i} = :e{i}")

        expr = "SET " + ", ".join(sets) if sets else ""
        if rems:
            expr += (" " if expr else "") + "REMOVE " + ", ".join(rems)

        kwargs = {
            "Key": {"username": username},
            "ConditionExpression": " AND ".join(conds),
            "ExpressionAttributeNames": names,
            "ReturnValues": "ALL_OLD" if return_old else "ALL_NEW",
        }
        if expr:
            kwargs["UpdateExpression"] = expr
        if values:
            kwargs["ExpressionAttributeValues"] = values
        try:
            return _from_ddb(self._t.update_item(**kwargs).get("Attributes", {"username": username, "state": IDLE}))
        except self._t.meta.client.exceptions.ConditionalCheckFailedException:
            raise Conflict(self.get(username)) from None
