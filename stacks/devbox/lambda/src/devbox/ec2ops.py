"""EC2 calls the worker makes, and how their failures map to messages.

Every resource the worker creates carries Stack=devbox and Owner=<username>;
the worker's IAM role can only touch resources tagged that way (iam_lambda.tf).
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from botocore.exceptions import ClientError

from .config import Config

ICE_CODES = {"InsufficientInstanceCapacity", "InsufficientCapacity", "Server.InsufficientInstanceCapacity"}
QUOTA_CODES = {"VcpuLimitExceeded", "InstanceLimitExceeded"}
UNSUPPORTED_CODES = {"Unsupported"}

HOME_TAG = "devbox:home"
SUPERSEDED_TAG = "devbox:superseded-at"
MOVE_SNAPSHOT_TAG = "devbox:move-snapshot"
ALLOWED_BLOCK_TAG = "devbox:allowed"


class LaunchError(Exception):
    def __init__(self, kind: str, code: str, message: str = ""):
        super().__init__(f"{kind}: {code}")
        self.kind = kind  # ice | quota | unsupported | other
        self.code = code
        self.message = message


def classify(code: str) -> str:
    if code in ICE_CODES:
        return "ice"
    if code in QUOTA_CODES:
        return "quota"
    if code in UNSUPPORTED_CODES:
        return "unsupported"
    return "other"


def error_code(exc: ClientError) -> str:
    return exc.response.get("Error", {}).get("Code", "Unknown")


def tags_of(resource: dict) -> dict[str, str]:
    return {t["Key"]: t["Value"] for t in resource.get("Tags", [])}


@dataclass
class Instance:
    instance_id: str
    state: str
    tags: dict
    launch_time: float
    state_reason: str = ""


class Ec2:
    def __init__(self, client, cfg: Config):
        self.c = client
        self.cfg = cfg

    def _tags(self, resource_type: str, extra: dict) -> list[dict]:
        tags = {**self.cfg.base_tags, "Stack": "devbox", **extra}
        return [{"ResourceType": resource_type, "Tags": [{"Key": k, "Value": str(v)} for k, v in tags.items()]}]

    # --- home volumes -----------------------------------------------------------

    def find_home_volumes(self, username: str) -> list[dict]:
        """The owner's canonical home volume(s): devbox:home = true."""
        out = []
        for page in self.c.get_paginator("describe_volumes").paginate(
            Filters=[
                {"Name": "tag:Stack", "Values": ["devbox"]},
                {"Name": "tag:Owner", "Values": [username]},
                {"Name": f"tag:{HOME_TAG}", "Values": ["true"]},
            ]
        ):
            out.extend(page["Volumes"])
        return out

    def create_home_volume(self, username: str, az: str, size_gib: int) -> str:
        resp = self.c.create_volume(
            AvailabilityZone=az,
            Size=size_gib,
            VolumeType="gp3",
            Encrypted=True,
            TagSpecifications=self._tags("volume", {"Name": f"devbox-home-{username}", "Owner": username, HOME_TAG: "true"}),
        )
        return resp["VolumeId"]

    def describe_volume(self, volume_id: str) -> dict | None:
        try:
            vols = self.c.describe_volumes(VolumeIds=[volume_id])["Volumes"]
        except ClientError as exc:
            if error_code(exc) == "InvalidVolume.NotFound":
                return None
            raise
        return vols[0] if vols else None

    def wait_volume_available(self, volume_id: str, tries: int = 30, delay: float = 2) -> bool:
        """True once the volume is available. A just-created volume can briefly
        be NotFound (EC2 is eventually consistent), which counts as "not yet"."""
        for i in range(tries):
            vol = self.describe_volume(volume_id)
            if vol is not None and vol.get("State") == "available":
                return True
            if vol is not None and vol.get("State") == "error":
                return False
            if i < tries - 1:
                time.sleep(delay)
        return False

    def mark_superseded(self, volume_id: str, now: float) -> None:
        """Retires a home volume: no more daily snapshots; deleted after retention."""
        self.c.create_tags(
            Resources=[volume_id],
            Tags=[{"Key": SUPERSEDED_TAG, "Value": str(int(now))}, {"Key": HOME_TAG, "Value": "superseded"}],
        )

    def mark_home(self, volume_id: str) -> None:
        self.c.create_tags(Resources=[volume_id], Tags=[{"Key": HOME_TAG, "Value": "true"}])

    def list_superseded_volumes(self) -> list[dict]:
        out = []
        for page in self.c.get_paginator("describe_volumes").paginate(
            Filters=[{"Name": "tag:Stack", "Values": ["devbox"]}, {"Name": "tag-key", "Values": [SUPERSEDED_TAG]}]
        ):
            out.extend(page["Volumes"])
        return out

    def list_pending_restores(self) -> list[dict]:
        """Volumes restored for a zone move that never became anyone's home."""
        out = []
        for page in self.c.get_paginator("describe_volumes").paginate(
            Filters=[{"Name": "tag:Stack", "Values": ["devbox"]}, {"Name": f"tag:{HOME_TAG}", "Values": ["pending"]}]
        ):
            out.extend(page["Volumes"])
        return out

    def delete_volume(self, volume_id: str) -> None:
        self.c.delete_volume(VolumeId=volume_id)

    # --- zone moves -------------------------------------------------------------

    def create_move_snapshot(self, volume_id: str, username: str) -> str:
        resp = self.c.create_snapshot(
            VolumeId=volume_id,
            Description=f"devbox zone move for {username}",
            TagSpecifications=self._tags("snapshot", {"Owner": username, MOVE_SNAPSHOT_TAG: "true"}),
        )
        return resp["SnapshotId"]

    def snapshot_state(self, snapshot_id: str) -> str:
        try:
            snaps = self.c.describe_snapshots(SnapshotIds=[snapshot_id])["Snapshots"]
        except ClientError as exc:
            if error_code(exc) == "InvalidSnapshot.NotFound":
                return "error"
            raise
        return snaps[0]["State"] if snaps else "error"

    def restore_volume(self, snapshot_id: str, az: str, size_gib: int, username: str) -> str:
        resp = self.c.create_volume(
            AvailabilityZone=az,
            SnapshotId=snapshot_id,
            Size=size_gib,
            VolumeType="gp3",
            Encrypted=True,
            VolumeInitializationRate=self.cfg.volume_init_rate_mibps,
            TagSpecifications=self._tags(
                "volume",
                {
                    "Name": f"devbox-home-{username}",
                    "Owner": username,
                    HOME_TAG: "pending",
                    "devbox:restored-from": snapshot_id,
                },
            ),
        )
        return resp["VolumeId"]

    def list_move_snapshots(self) -> list[dict]:
        out = []
        for page in self.c.get_paginator("describe_snapshots").paginate(
            OwnerIds=["self"],
            Filters=[{"Name": "tag:Stack", "Values": ["devbox"]}, {"Name": f"tag:{MOVE_SNAPSHOT_TAG}", "Values": ["true"]}],
        ):
            out.extend(page["Snapshots"])
        return out

    def delete_snapshot(self, snapshot_id: str) -> None:
        self.c.delete_snapshot(SnapshotId=snapshot_id)

    # --- instances ----------------------------------------------------------------

    def run_instance(
        self,
        *,
        username: str,
        session_id: str,
        attempt: int,
        instance_type: str,
        az: str,
        volume_id: str,
        reservation_id: str | None = None,
    ) -> str:
        kwargs: dict = {
            "LaunchTemplate": {"LaunchTemplateId": self.cfg.launch_template_id, "Version": "$Default"},
            "InstanceType": instance_type,
            "SubnetId": self.cfg.subnets_by_az[az],
            "MinCount": 1,
            "MaxCount": 1,
            # Same token, same request: a retried call can't start a second box.
            "ClientToken": f"{session_id}-{attempt}",
            "TagSpecifications": self._tags(
                "instance",
                {
                    "Name": f"devbox-{username}",
                    "Owner": username,
                    "devbox:home-volume": volume_id,
                    "devbox:session": session_id,
                },
            )
            + self._tags("volume", {"Owner": username})
            + self._tags("network-interface", {"Owner": username}),
        }
        if reservation_id:
            kwargs["InstanceMarketOptions"] = {"MarketType": "capacity-block"}
            kwargs["CapacityReservationSpecification"] = {"CapacityReservationTarget": {"CapacityReservationId": reservation_id}}
        try:
            resp = self.c.run_instances(**kwargs)
        except ClientError as exc:
            code = error_code(exc)
            raise LaunchError(classify(code), code, exc.response.get("Error", {}).get("Message", "")) from None
        return resp["Instances"][0]["InstanceId"]

    def describe_instance(self, instance_id: str) -> Instance | None:
        try:
            res = self.c.describe_instances(InstanceIds=[instance_id])["Reservations"]
        except ClientError as exc:
            if error_code(exc) == "InvalidInstanceID.NotFound":
                return None
            raise
        for r in res:
            for i in r["Instances"]:
                return _instance(i)
        return None

    def list_devbox_instances(self) -> dict[str, Instance]:
        out = {}
        for page in self.c.get_paginator("describe_instances").paginate(Filters=[{"Name": "tag:Stack", "Values": ["devbox"]}]):
            for r in page["Reservations"]:
                for i in r["Instances"]:
                    inst = _instance(i)
                    out[inst.instance_id] = inst
        return out

    def attach(self, instance_id: str, volume_id: str) -> None:
        # Volumes attached after launch default to DeleteOnTermination=false:
        # terminating the box leaves the home volume intact.
        self.c.attach_volume(InstanceId=instance_id, VolumeId=volume_id, Device=self.cfg.home_device_name)

    def terminate(self, instance_id: str) -> None:
        try:
            self.c.terminate_instances(InstanceIds=[instance_id])
        except ClientError as exc:
            if error_code(exc) != "InvalidInstanceID.NotFound":
                raise

    def offering_azs(self, instance_type: str) -> set[str]:
        """Zones with a dev-box subnet that offer ``instance_type`` at all."""
        resp = self.c.describe_instance_type_offerings(
            LocationType="availability-zone",
            Filters=[{"Name": "instance-type", "Values": [instance_type]}],
        )
        offered = {o["Location"] for o in resp.get("InstanceTypeOfferings", [])}
        return offered & set(self.cfg.subnets_by_az)

    def describe_reservation(self, reservation_id: str) -> dict | None:
        try:
            res = self.c.describe_capacity_reservations(CapacityReservationIds=[reservation_id])
        except ClientError as exc:
            if error_code(exc) in ("InvalidCapacityReservationId.NotFound", "InvalidCapacityReservationId.Malformed"):
                return None
            raise
        crs = res.get("CapacityReservations", [])
        return crs[0] if crs else None


def _instance(i: dict) -> Instance:
    lt = i.get("LaunchTime")
    return Instance(
        instance_id=i["InstanceId"],
        state=i["State"]["Name"],
        tags=tags_of(i),
        launch_time=lt.timestamp() if lt is not None else 0.0,
        state_reason=(i.get("StateReason") or {}).get("Code", ""),
    )
