"""The scientist registry: one SSM String parameter per scientist (state.tf)."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass

CACHE_TTL_S = 300  # an offboarded scientist loses access within five minutes


@dataclass(frozen=True)
class Scientist:
    username: str
    uid: int
    slack_user_id: str
    home_volume_gib: int
    preferred_az: str
    admin: bool = False


class Registry:
    def __init__(self, ssm, path: str, now: Callable[[], float] = time.time, ttl: float = CACHE_TTL_S):
        self._ssm = ssm
        self._path = path.rstrip("/")
        self._now = now
        self._ttl = ttl
        self._cache: dict[str, Scientist] | None = None
        self._loaded_at = float("-inf")

    def all(self) -> dict[str, Scientist]:
        if self._cache is None or self._now() - self._loaded_at > self._ttl:
            self._cache = self._load()
            self._loaded_at = self._now()
        return self._cache

    def get(self, username: str) -> Scientist | None:
        return self.all().get(username)

    def by_slack_id(self, slack_user_id: str) -> Scientist | None:
        for s in self.all().values():
            if s.slack_user_id == slack_user_id:
                return s
        return None

    def admins(self) -> list[Scientist]:
        return [s for s in self.all().values() if s.admin]

    def _load(self) -> dict[str, Scientist]:
        out: dict[str, Scientist] = {}
        kwargs = {"Path": self._path + "/", "Recursive": False}
        while True:
            page = self._ssm.get_parameters_by_path(**kwargs)
            for p in page.get("Parameters", []):
                v = json.loads(p["Value"])
                out[v["username"]] = Scientist(
                    username=v["username"],
                    uid=int(v["uid"]),
                    slack_user_id=v["slack_user_id"],
                    home_volume_gib=int(v["home_volume_gib"]),
                    preferred_az=v["preferred_az"],
                    admin=bool(v.get("admin", False)),
                )
            token = page.get("NextToken")
            if not token:
                return out
            kwargs["NextToken"] = token
