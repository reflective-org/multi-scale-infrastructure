"""scripts/capacity-probe.sh and scripts/devbox-ssh-config.sh, run offline.

The probe runs for real against a fake `aws` on PATH that answers from
environment variables and logs every call, so its launch, classify, record and
clean-up paths are exercised without an AWS account. Uses /bin/bash, the
bash 3.2 that macOS ships, when present.
"""

from __future__ import annotations

import csv
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
PROBE = REPO / "scripts" / "capacity-probe.sh"
SSH_CONFIG = REPO / "scripts" / "devbox-ssh-config.sh"
BASH = "/bin/bash" if Path("/bin/bash").exists() else shutil.which("bash")

FAKE_AWS = r"""#!/usr/bin/env bash
# A stand-in for the AWS CLI, driven by FAKE_* environment variables.
echo "$*" >> "$FAKE_LOG"
args=()
while [ $# -gt 0 ]; do
  case "$1" in --region|--profile) shift 2 ;; *) args+=("$1"); shift ;; esac
done
set -- "${args[@]}"
joined=" $* "
case "$1 $2" in
  "ec2 describe-instances")
    if [[ "$joined" == *"tag:Stack,Values=devbox "* ]]; then echo "${FAKE_SESSIONS:-}"; exit 0; fi
    echo -e "running\tNone" ;;
  "service-quotas get-service-quota")
    case "$joined" in *L-DB2E81BA*) echo "${FAKE_QUOTA_G:-0.0}" ;; *) echo "${FAKE_QUOTA:-128.0}" ;; esac ;;
  "ec2 describe-instance-types")
    case "$joined" in
      *p4d.24xlarge*) echo 96 ;; *p5.48xlarge*) echo 192 ;; *p5.4xlarge*) echo 16 ;;
      *g6e.48xlarge*) echo 192 ;; *g6e.12xlarge*) echo 48 ;; *g6e.4xlarge*) echo 16 ;;
    esac ;;
  "ec2 describe-instance-type-offerings") echo -e "${FAKE_OFFERED:-us-east-2a\tus-east-2b}" ;;
  "ec2 describe-subnets") echo -e "us-east-2a\tsubnet-0def0a\nus-east-2b\tsubnet-0def0b" ;;
  "ec2 run-instances")
    for s in ${FAKE_ICE_SUBNETS:-}; do
      if [[ "$joined" == *" --subnet-id $s "* ]]; then
        echo "An error occurred (InsufficientInstanceCapacity) when calling the RunInstances operation: none" >&2
        exit 254
      fi
    done
    n=$(( $(grep -c 'run-instances' "$FAKE_LOG") ))
    printf 'i-%017d\n' "$n" ;;
  "ec2 terminate-instances") echo '{}' ;;
  "ec2 wait") exit 0 ;;
  "ssm describe-instance-information") echo Online ;;
  *) echo "fake aws: unhandled: $*" >&2; exit 2 ;;
esac
"""


@pytest.fixture
def fake_aws(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    aws = bindir / "aws"
    aws.write_text(FAKE_AWS)
    aws.chmod(0o755)
    log = tmp_path / "aws.log"
    log.write_text("")

    def run(*args: str, **env: str) -> subprocess.CompletedProcess:
        e = {
            **os.environ,
            "PATH": f"{bindir}:{os.environ['PATH']}",
            "FAKE_LOG": str(log),
            "PROBE_POLL_S": "0",
            **env,
        }
        return subprocess.run([BASH, str(PROBE), *args], capture_output=True, text=True, env=e, cwd=tmp_path)

    def calls(word: str) -> list[str]:
        return [line for line in log.read_text().splitlines() if word in line]

    return run, calls, tmp_path


SUBNETS = "us-east-2a=subnet-0aaa,us-east-2b=subnet-0bbb"


def rows(path: Path) -> list[dict]:
    with path.open() as f:
        return list(csv.DictReader(f))


# --- dry run and argument errors -------------------------------------------------------


def test_dry_run_prints_one_launch_per_type_and_zone_and_calls_nothing(fake_aws):
    run, calls, _ = fake_aws
    r = run("--dry-run", "--subnets", SUBNETS)
    assert r.returncode == 0, r.stderr
    launches = [line for line in r.stderr.splitlines() if line.startswith("+ aws ec2 run-instances")]
    assert len(launches) == 8  # default types (8×A100, 1×H100, 1×L40S, 4×L40S) × two zones
    for itype in ("p4d.24xlarge", "p5.4xlarge", "g6e.4xlarge", "g6e.12xlarge"):
        assert sum(f"--instance-type {itype} " in line + " " for line in launches) == 2, itype
    assert not any("p5.48xlarge" in line or "g6e.48xlarge" in line for line in launches)
    for line in launches:
        assert "shutdown -h +15" in line and "--instance-initiated-shutdown-behavior terminate" in line
        assert "Key=Stack\\,Value=devbox-probe" in line
    assert calls("") == []


def test_g_types_are_skipped_while_the_g_quota_is_zero(fake_aws):
    run, calls, tmp = fake_aws
    r = run("--subnets", SUBNETS)  # default types; the fake G quota is 0 like the real account's
    assert r.returncode == 0, r.stderr
    assert "On-Demand P quota (L-417A185B) in us-east-2: 128 vCPUs" in r.stderr
    assert "On-Demand G and VT quota (L-DB2E81BA) in us-east-2: 0 vCPUs" in r.stderr
    launched = " ".join(calls("run-instances"))
    assert "p4d.24xlarge" in launched and "g6e" not in launched
    skipped = {(row["instance_type"], row["detail"]) for row in rows(tmp / "capacity-probe.csv") if row["result"] == "quota-skip"}
    assert skipped == {("g6e.4xlarge", "needs 16 vCPUs; G and VT quota 0"), ("g6e.12xlarge", "needs 48 vCPUs; G and VT quota 0")}
    assert "raise L-DB2E81BA to probe it" in r.stderr


def test_g_types_launch_once_the_g_quota_allows(fake_aws):
    run, calls, tmp = fake_aws
    r = run("--subnets", SUBNETS, "--types", "l40sx1,l40sx4,l40sx8", FAKE_QUOTA_G="128.0")
    assert r.returncode == 0, r.stderr
    assert "L-417A185B" not in " ".join(calls("service-quotas"))  # no P types asked for, so no P quota read
    results = {(row["instance_type"], row["result"]) for row in rows(tmp / "capacity-probe.csv")}
    assert results == {("g6e.4xlarge", "ok"), ("g6e.12xlarge", "ok"), ("g6e.48xlarge", "quota-skip")}


def test_eight_h100s_are_one_flag_away(fake_aws):
    run, _, _ = fake_aws
    for types in ("a100x8,h100x1,h100x8", "all", "h100x8"):
        r = run("--dry-run", "--subnets", SUBNETS, "--types", types)
        assert r.returncode == 0, r.stderr
        assert "p5.48xlarge" in r.stderr
    r = run("--dry-run", "--subnets", SUBNETS, PROBE_TYPES="h100x8")
    assert "p5.48xlarge" in r.stderr and "p4d.24xlarge" not in r.stderr


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--dry-run", "--subnets", SUBNETS, "--azs", "us-east-2c"], "no subnet for us-east-2c"),
        (["--dry-run", "--subnets", SUBNETS, "--mode", "fast"], "unknown --mode"),
        (["--dry-run", "--subnets", SUBNETS, "--mode", "reachable"], "needs --instance-profile"),
        (["--dry-run"], "no network given"),
        (["--dry-run", "--subnets", "us-east-2a:subnet-1"], "bad --subnets entry"),
        (["--dry-run", "--subnets", SUBNETS, "--types", "a10"], "unknown instance type"),
        (["--bogus"], "unknown option"),
    ],
)
def test_bad_arguments_fail_with_a_remediation(fake_aws, args, message):
    run, calls, _ = fake_aws
    r = run(*args)
    assert r.returncode != 0
    assert message in r.stderr and "->" in r.stderr
    assert calls("run-instances") == []


# --- real runs against the fake CLI -------------------------------------------------------


def test_round_records_ok_ice_unsupported_and_quota_skip(fake_aws):
    run, calls, tmp = fake_aws
    r = run(
        "--subnets",
        SUBNETS + ",us-east-2c=subnet-0ccc",
        "--types",
        "all",
        FAKE_QUOTA="128.0",
        FAKE_ICE_SUBNETS="subnet-0bbb",
        FAKE_OFFERED="us-east-2a\tus-east-2b",
    )
    assert r.returncode == 0, r.stderr
    got = {(x["instance_type"], x["az"]): x for x in rows(tmp / "capacity-probe.csv")}
    assert got[("p4d.24xlarge", "us-east-2a")]["result"] == "ok"
    assert got[("p4d.24xlarge", "us-east-2a")]["seconds_to_running"] != ""
    assert got[("p4d.24xlarge", "us-east-2b")]["result"] == "ICE"
    assert got[("p4d.24xlarge", "us-east-2c")]["result"] == "unsupported"
    assert got[("p5.4xlarge", "us-east-2a")]["result"] == "ok"
    # 192 vCPUs > 128: recorded, never launched.
    assert {got[("p5.48xlarge", az)]["result"] for az in ("us-east-2a", "us-east-2b", "us-east-2c")} == {"quota-skip"}
    assert not any("p5.48xlarge" in c for c in calls("run-instances"))
    # Every launched instance was terminated and waited for.
    launched = [x["instance_id"] for x in got.values() if x["instance_id"]]
    assert len(launched) == 2
    for iid in launched:
        assert any(iid in c for c in calls("terminate-instances"))
    assert len(calls("wait instance-terminated")) == 2


def test_csv_header_written_once_across_runs(fake_aws):
    run, _, tmp = fake_aws
    run("--subnets", SUBNETS, "--types", "h100x1")
    run("--subnets", SUBNETS, "--types", "h100x1")
    lines = (tmp / "capacity-probe.csv").read_text().splitlines()
    assert lines[0].startswith("timestamp_utc,") and sum(line.startswith("timestamp_utc,") for line in lines) == 1
    assert len(lines) == 5


def test_refuses_while_dev_box_sessions_run(fake_aws):
    run, calls, _ = fake_aws
    r = run("--subnets", SUBNETS, FAKE_SESSIONS="i-0session")
    assert r.returncode != 0 and "share the GPU quota" in r.stderr
    assert calls("run-instances") == []
    r = run("--subnets", SUBNETS, "--types", "h100x1", "--force", FAKE_SESSIONS="i-0session")
    assert r.returncode == 0 and calls("run-instances")


def test_reachable_mode_records_time_to_connect(fake_aws):
    run, calls, tmp = fake_aws
    r = run("--subnets", "us-east-2a=subnet-0aaa", "--types", "h100x1", "--mode", "reachable", "--instance-profile", "multi-scale-devbox-box-1")
    assert r.returncode == 0, r.stderr
    (row,) = rows(tmp / "capacity-probe.csv")
    assert row["result"] == "ok" and row["seconds_to_reachable"] != ""
    assert "--iam-instance-profile Name=multi-scale-devbox-box-1" in (tmp / "aws.log").read_text()


def test_default_vpc_mode_finds_subnets(fake_aws):
    run, calls, _ = fake_aws
    r = run("--default-vpc", "--types", "h100x1")
    assert r.returncode == 0, r.stderr
    assert any("subnet-0def0a" in c for c in calls("run-instances"))


def test_summary_reports_rates_and_the_80_percent_bar(fake_aws, tmp_path):
    run, _, _ = fake_aws
    data = tmp_path / "results.csv"
    lines = ["timestamp_utc,region,az,instance_type,mode,result,seconds_to_running,seconds_to_reachable,instance_id,detail"]
    for i in range(10):
        res = "ok" if i < 9 else "ICE"
        lines.append(f"2026-12-0{1 + i % 5}T1{i % 8}:00:00Z,us-east-2,us-east-2a,p4d.24xlarge,availability,{res},{40 + i},,i-{i},")
    for i in range(10):
        res = "ok" if i < 5 else "ICE"
        lines.append(f"2026-12-01T14:00:00Z,us-east-2,us-east-2b,p5.4xlarge,availability,{res},30,,i-b{i},")
    lines.append("2026-12-01T14:00:00Z,us-east-2,us-east-2a,p5.48xlarge,availability,quota-skip,,,,needs 192 vCPUs; quota 128")
    data.write_text("\n".join(lines) + "\n")
    r = run("--summary", str(data))
    assert r.returncode == 0, r.stderr
    out = r.stdout
    assert "p4d.24xlarge: best zone us-east-2a, 90% of launches succeeded" in out and "MEETS the 80% bar" in out
    assert "p5.4xlarge: best zone us-east-2b, 50% of launches succeeded" in out and "misses the 80% bar" in out
    assert "p5.48xlarge: not probed (quota too small)" in out
    assert "Failures by UTC hour" in out


def test_summary_when_every_launch_failed(fake_aws, tmp_path):
    run, _, _ = fake_aws
    data = tmp_path / "results.csv"
    lines = ["timestamp_utc,region,az,instance_type,mode,result,seconds_to_running,seconds_to_reachable,instance_id,detail"]
    for az in ("a", "b", "c"):
        lines.append(f"2026-12-01T22:39:00Z,us-east-2,us-east-2{az},p4d.24xlarge,availability,ICE,,,,InsufficientInstanceCapacity")
    data.write_text("\n".join(lines) + "\n")
    r = run("--summary", str(data))
    assert r.returncode == 0, r.stderr
    assert "p4d.24xlarge: no launch succeeded in any zone -> misses the 80% bar" in r.stdout
    assert "connectable" not in r.stdout.split("\n\n")[1]


def test_probe_passes_shellcheck():
    if shutil.which("shellcheck") is None:
        pytest.skip("shellcheck not installed")
    for script in (PROBE, SSH_CONFIG):
        r = subprocess.run(["shellcheck", str(script)], capture_output=True, text=True)
        assert r.returncode == 0, r.stdout


# --- ssh config helper --------------------------------------------------------------------------


def ssh_config(*args):
    return subprocess.run([BASH, str(SSH_CONFIG), *args], capture_output=True, text=True)


def test_ssh_config_block():
    r = ssh_config("alice", "--region", "us-east-2", "--profile", "science")
    assert r.returncode == 0, r.stderr
    out = r.stdout
    assert "Host devbox" in out and "User alice" in out
    assert "--document-name AWS-StartSSHSession --parameters portNumber=%p" in out
    assert "Name=tag:Owner,Values=alice" in out and "--profile science" in out
    assert "ForwardAgent yes" in out and "ServerAliveInterval 30" in out
    assert "IdentityFile" not in out and ".pem" not in out


def test_ssh_config_proxy_command_is_valid_shell():
    out = ssh_config("alice").stdout
    proxy = next(line.strip() for line in out.splitlines() if line.strip().startswith("ProxyCommand"))
    command = proxy.removeprefix("ProxyCommand ").replace("%p", "22")
    r = subprocess.run([BASH, "-n", "-c", command], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


@pytest.mark.parametrize("args", [[], ["Alice!"], ["alice", "--region", "nowhere"], ["alice", "bob"]])
def test_ssh_config_rejects_bad_input(args):
    assert ssh_config(*args).returncode != 0
