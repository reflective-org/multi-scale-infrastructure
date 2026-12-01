"""The EC2 wrapper's actual API calls, checked against botocore's models with Stubber."""

from datetime import UTC, datetime

import boto3
import pytest
from botocore.stub import ANY, Stubber

from devbox.ec2ops import Ec2, LaunchError, classify

from conftest import make_config


@pytest.fixture
def ec2():
    client = boto3.client("ec2", region_name="us-east-2")
    with Stubber(client) as stub:
        yield Ec2(client, make_config()), stub


def test_classify():
    assert classify("InsufficientInstanceCapacity") == "ice"
    assert classify("VcpuLimitExceeded") == "quota"
    assert classify("InstanceLimitExceeded") == "quota"
    assert classify("Unsupported") == "unsupported"
    assert classify("UnauthorizedOperation") == "other"


def test_run_instance_request(ec2):
    e, stub = ec2
    stub.add_response(
        "run_instances",
        {"Instances": [{"InstanceId": "i-0abc"}]},
        {
            "LaunchTemplate": {"LaunchTemplateId": "lt-0123456789abcdef0", "Version": "$Default"},
            "InstanceType": "p4d.24xlarge",
            "SubnetId": "subnet-b",
            "MinCount": 1,
            "MaxCount": 1,
            "ClientToken": "sess1-2",
            "TagSpecifications": ANY,
        },
    )
    iid = e.run_instance(username="alice", session_id="sess1", attempt=2, instance_type="p4d.24xlarge", az="us-east-2b", volume_id="vol-1")
    assert iid == "i-0abc"


def test_run_instance_tags_carry_stack_owner_and_home(ec2, monkeypatch):
    e, _ = ec2
    seen = {}
    monkeypatch.setattr(e.c, "run_instances", lambda **kw: seen.update(kw) or {"Instances": [{"InstanceId": "i-1"}]})
    e.run_instance(username="alice", session_id="s", attempt=1, instance_type="p5.4xlarge", az="us-east-2a", volume_id="vol-9")
    specs = {s["ResourceType"]: {t["Key"]: t["Value"] for t in s["Tags"]} for s in seen["TagSpecifications"]}
    assert specs["instance"]["Stack"] == "devbox" and specs["instance"]["Owner"] == "alice"
    assert specs["instance"]["devbox:home-volume"] == "vol-9" and specs["instance"]["devbox:session"] == "s"
    assert specs["volume"]["Stack"] == "devbox" and specs["network-interface"]["Stack"] == "devbox"
    assert "InstanceMarketOptions" not in seen


def test_run_instance_into_a_capacity_block(ec2, monkeypatch):
    e, _ = ec2
    seen = {}
    monkeypatch.setattr(e.c, "run_instances", lambda **kw: seen.update(kw) or {"Instances": [{"InstanceId": "i-1"}]})
    e.run_instance(
        username="a", session_id="s", attempt=1, instance_type="p5.48xlarge", az="us-east-2a", volume_id="v", reservation_id="cr-1"
    )
    assert seen["InstanceMarketOptions"] == {"MarketType": "capacity-block"}
    assert seen["CapacityReservationSpecification"] == {"CapacityReservationTarget": {"CapacityReservationId": "cr-1"}}


def test_run_instance_errors_are_classified(ec2):
    e, stub = ec2
    stub.add_client_error("run_instances", service_error_code="InsufficientInstanceCapacity", service_message="none")
    with pytest.raises(LaunchError) as err:
        e.run_instance(username="a", session_id="s", attempt=1, instance_type="p4d.24xlarge", az="us-east-2a", volume_id="v")
    assert err.value.kind == "ice" and err.value.code == "InsufficientInstanceCapacity"


def test_attach_passes_device_and_no_delete_on_termination(ec2):
    e, stub = ec2
    stub.add_response("attach_volume", {}, {"InstanceId": "i-1", "VolumeId": "vol-1", "Device": "/dev/sdf"})
    e.attach("i-1", "vol-1")


def test_home_volume_is_encrypted_gp3_and_tagged(ec2):
    e, stub = ec2
    stub.add_response(
        "create_volume",
        {"VolumeId": "vol-new"},
        {
            "AvailabilityZone": "us-east-2b",
            "Size": 500,
            "VolumeType": "gp3",
            "Encrypted": True,
            "TagSpecifications": [
                {
                    "ResourceType": "volume",
                    "Tags": [
                        {"Key": "Project", "Value": "multi-scale-devbox"},
                        {"Key": "Stack", "Value": "devbox"},
                        {"Key": "Name", "Value": "devbox-home-alice"},
                        {"Key": "Owner", "Value": "alice"},
                        {"Key": "devbox:home", "Value": "true"},
                    ],
                }
            ],
        },
    )
    assert e.create_home_volume("alice", "us-east-2b", 500) == "vol-new"


def test_restore_uses_the_initialization_rate(ec2):
    e, stub = ec2
    stub.add_response(
        "create_volume",
        {"VolumeId": "vol-r"},
        {
            "AvailabilityZone": "us-east-2a",
            "SnapshotId": "snap-1",
            "Size": 500,
            "VolumeType": "gp3",
            "Encrypted": True,
            "VolumeInitializationRate": 300,
            "TagSpecifications": ANY,
        },
    )
    assert e.restore_volume("snap-1", "us-east-2a", 500, "alice") == "vol-r"


def test_superseding_retags_only_the_allowed_keys(ec2):
    e, stub = ec2
    stub.add_response(
        "create_tags",
        {},
        {
            "Resources": ["vol-1"],
            "Tags": [{"Key": "devbox:superseded-at", "Value": "1800000000"}, {"Key": "devbox:home", "Value": "superseded"}],
        },
    )
    e.mark_superseded("vol-1", 1_800_000_000.9)


def test_offering_azs_limited_to_devbox_subnets(ec2):
    e, stub = ec2
    stub.add_response(
        "describe_instance_type_offerings",
        {
            "InstanceTypeOfferings": [
                {"InstanceType": "p4d.24xlarge", "LocationType": "availability-zone", "Location": z} for z in ("us-east-2a", "us-east-2d")
            ]
        },
        {"LocationType": "availability-zone", "Filters": [{"Name": "instance-type", "Values": ["p4d.24xlarge"]}]},
    )
    assert e.offering_azs("p4d.24xlarge") == {"us-east-2a"}


def test_describe_instance_missing_is_none(ec2):
    e, stub = ec2
    stub.add_client_error("describe_instances", service_error_code="InvalidInstanceID.NotFound")
    assert e.describe_instance("i-gone") is None


def test_describe_instance_parses_state_tags_and_reason(ec2):
    e, stub = ec2
    stub.add_response(
        "describe_instances",
        {
            "Reservations": [
                {
                    "Instances": [
                        {
                            "InstanceId": "i-1",
                            "State": {"Name": "terminated", "Code": 48},
                            "Tags": [{"Key": "Owner", "Value": "alice"}],
                            "LaunchTime": datetime(2026, 1, 1, tzinfo=UTC),
                            "StateReason": {"Code": "Client.InstanceInitiatedShutdown", "Message": "x"},
                        }
                    ]
                }
            ]
        },
        {"InstanceIds": ["i-1"]},
    )
    inst = e.describe_instance("i-1")
    assert (inst.state, inst.tags["Owner"], inst.state_reason) == ("terminated", "alice", "Client.InstanceInitiatedShutdown")
