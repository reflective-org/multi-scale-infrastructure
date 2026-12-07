"""Reads the per-box metrics the boot script's timer publishes."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

ACTIVITY_METRICS = ("GPUUtilMax", "BusyCores", "NetworkMbps")


@dataclass
class Series:
    timestamps: list[float]
    values: list[float]


def _dt(t: float) -> datetime:
    return datetime.fromtimestamp(t, tz=UTC)


class Metrics:
    def __init__(self, client, namespace: str):
        self.c = client
        self.ns = namespace

    def _query(self, instance_id: str, names: tuple[str, ...], stat: str, start: float, end: float) -> dict[str, Series]:
        queries = [
            {
                "Id": f"m{i}",
                "Label": name,
                "MetricStat": {
                    "Metric": {
                        "Namespace": self.ns,
                        "MetricName": name,
                        "Dimensions": [{"Name": "InstanceId", "Value": instance_id}],
                    },
                    "Period": 60,
                    "Stat": stat,
                },
                "ReturnData": True,
            }
            for i, name in enumerate(names)
        ]
        out = {n: Series([], []) for n in names}
        kwargs = {"MetricDataQueries": queries, "StartTime": _dt(start), "EndTime": _dt(end)}
        while True:
            resp = self.c.get_metric_data(**kwargs)
            for r in resp.get("MetricDataResults", []):
                s = out[r["Label"]]
                s.timestamps.extend(t.timestamp() for t in r.get("Timestamps", []))
                s.values.extend(float(v) for v in r.get("Values", []))
            if not resp.get("NextToken"):
                return out
            kwargs["NextToken"] = resp["NextToken"]

    def activity(self, instance_id: str, start: float, end: float) -> dict[str, Series]:
        return self._query(instance_id, ACTIVITY_METRICS, "Maximum", start, end)

    def boot_complete(self, instance_id: str, since: float, now: float) -> bool:
        s = self._query(instance_id, ("BootComplete",), "Sum", since - 120, now + 60)["BootComplete"]
        return any(v > 0 for v in s.values)
