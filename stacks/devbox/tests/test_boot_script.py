"""The boot and metrics scripts, rendered and exercised offline.

Renders the two templates the way templatefile() does, lints them with
shellcheck, and runs the boot script's home-volume functions against fake
/dev/disk/by-id links with stubbed blkid/mkfs/shutdown, so the
never-reformat-a-home and self-terminate paths are proven without a VM.

Also holds the repository-wide static checks the plan tests can't express
(no secret version resource, nothing Terraform-owned that holds scientist data).

Run: stacks/devbox/lambda/.venv/bin/python -m pytest stacks/devbox/tests
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

STACK = Path(__file__).resolve().parents[1]
TEMPLATES = STACK / "templates"

METRICS_VARS = {
    "region": "us-east-2",
    "metric_namespace": "MultiScale/Devbox",
    "idle_gpu_threshold_pct": "5",
    "idle_busy_cores": "1",
    "idle_network_mbps": "5",
    "idle_minutes": "60",
    "idle_grace_minutes": "30",
}


def render(name: str, values: dict[str, str]) -> str:
    """templatefile() semantics for what these templates use: ${var}, $${ and %%{ escapes."""
    text = (TEMPLATES / name).read_text()

    def sub(m: re.Match) -> str:
        if m.group(1):  # $${ escape
            return "${"
        key = m.group(2)
        if key not in values:
            raise KeyError(f"{name} uses ${{{key}}} but no value was given")
        return values[key]

    out = re.sub(r"(\$\$\{)|\$\{([A-Za-z_][A-Za-z0-9_]*)\}", sub, text)
    assert "%{" not in out.replace("%%{", ""), "template directives are not expected here"
    return out.replace("%%{", "%{")


@pytest.fixture(scope="module")
def metrics_script() -> str:
    return render("devbox-metrics.sh.tpl", METRICS_VARS)


@pytest.fixture(scope="module")
def boot_script(metrics_script) -> str:
    return render(
        "user_data.sh.tpl",
        {
            "region": "us-east-2",
            "registry_path": "/multi-scale-devbox/scientists",
            "metric_namespace": "MultiScale/Devbox",
            "canned_data_bucket": "",
            "canned_data_prefix": "",
            "metrics_script": metrics_script,
        },
    )


def _shellcheck(text: str, tmp_path: Path, name: str) -> None:
    if shutil.which("shellcheck") is None:
        pytest.skip("shellcheck not installed")
    f = tmp_path / name
    f.write_text(text)
    r = subprocess.run(["shellcheck", "-s", "bash", str(f)], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


def test_rendered_scripts_parse_and_lint(boot_script, metrics_script, tmp_path):
    for name, text in (("boot.sh", boot_script), ("metrics.sh", metrics_script)):
        f = tmp_path / name
        f.write_text(text)
        r = subprocess.run(["bash", "-n", str(f)], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        _shellcheck(text, tmp_path, name)


def test_metrics_script_is_embedded_verbatim(boot_script, metrics_script):
    assert metrics_script in boot_script


# --- the home-volume functions, against fakes -------------------------------------------


@pytest.fixture
def harness(tmp_path, boot_script):
    """A directory with fake by-id links and stub commands; returns a runner."""
    byid = tmp_path / "by-id"
    byid.mkdir()
    stubs = tmp_path / "bin"
    stubs.mkdir()
    log = tmp_path / "calls.log"
    script = tmp_path / "boot.sh"
    script.write_text(boot_script)

    def stub(name: str, body: str) -> None:
        p = stubs / name
        p.write_text(f"#!/usr/bin/env bash\necho \"{name} $*\" >> {log}\n{body}\n")
        p.chmod(0o755)

    stub("mkfs.xfs", "exit 0")
    stub("shutdown", "exit 0")
    stub("blkid", 'case "$FAKE_BLKID" in fs) exit 0;; blank) exit 2;; *) exit 8;; esac')

    def run(snippet: str, blkid: str = "blank", tries: int = 2) -> subprocess.CompletedProcess:
        env = {
            **os.environ,
            "PATH": f"{stubs}:{os.environ['PATH']}",
            "DEVBOX_BOOT_SOURCE_ONLY": "1",
            "DEVBOX_DISK_BY_ID": str(byid),
            "DEVBOX_DEVICE_WAIT_TRIES": str(tries),
            "DEVBOX_DEVICE_WAIT_SLEEP": "0",
            "FAKE_BLKID": blkid,
        }
        return subprocess.run(["bash", "-c", f"source {script}\n{snippet}"], capture_output=True, text=True, env=env)

    def calls() -> list[str]:
        return log.read_text().splitlines() if log.exists() else []

    def attach(vol: str) -> Path:
        dev = tmp_path / "nvme1n1"
        dev.write_text("")
        link = byid / f"nvme-Amazon_Elastic_Block_Store_{vol.replace('-', '')}"
        link.symlink_to(dev)
        return dev

    return run, calls, attach


def test_finds_the_home_device_by_volume_id(harness):
    run, _, attach = harness
    dev = attach("vol-0abc123")
    r = run('wait_for_home_device vol-0abc123')
    assert r.returncode == 0, r.stderr
    assert Path(r.stdout.strip()) == dev.resolve()


def test_a_different_volume_is_not_mistaken_for_home(harness):
    run, _, attach = harness
    attach("vol-0other")
    r = run('wait_for_home_device vol-0abc123')
    assert r.returncode != 0


def test_existing_filesystem_is_never_reformatted(harness):
    run, calls, attach = harness
    dev = attach("vol-0abc123")
    r = run(f"ensure_home_filesystem {dev}", blkid="fs")
    assert r.returncode == 0 and r.stdout.strip() == "0"
    assert not any(c.startswith("mkfs.xfs") for c in calls())


def test_blank_volume_is_formatted_once(harness):
    run, calls, attach = harness
    dev = attach("vol-0abc123")
    r = run(f"ensure_home_filesystem {dev}", blkid="blank")
    assert r.returncode == 0 and r.stdout.strip() == "1"
    assert [c for c in calls() if c.startswith("mkfs.xfs")] == [f"mkfs.xfs -q -L devbox-home {dev}"]


def test_unreadable_volume_is_not_formatted(harness):
    run, calls, attach = harness
    dev = attach("vol-0abc123")
    r = run(f"ensure_home_filesystem {dev}", blkid="error")
    assert r.returncode != 0
    assert not any(c.startswith("mkfs.xfs") for c in calls())


def test_missing_home_volume_shuts_the_box_down(harness):
    run, calls, _ = harness
    # The same pattern main() uses: a device that never appears goes to fail().
    r = run('dev="$(wait_for_home_device vol-0abc123)" || fail "home volume vol-0abc123 never appeared"')
    assert r.returncode == 1
    assert "FATAL: home volume vol-0abc123 never appeared" in r.stdout
    assert "shutdown -h now" in calls()


# --- repository-wide static checks ------------------------------------------------------


def _tf() -> str:
    return "\n".join(p.read_text() for p in sorted(STACK.glob("*.tf")))


def _strip_comments(hcl: str) -> str:
    return "\n".join(line for line in hcl.splitlines() if not line.lstrip().startswith("#"))


def test_no_secret_value_is_ever_declared():
    assert not re.search(r'resource\s+"aws_secretsmanager_secret_version"', _strip_comments(_tf()))


def test_ae7_no_terraform_owned_instances_or_volumes():
    code = _strip_comments(_tf())
    for kind in ("aws_instance", "aws_ebs_volume", "aws_volume_attachment", "aws_ebs_snapshot"):
        assert not re.search(rf'resource\s+"{kind}"', code), f"{kind} would put scientist data in state"


def test_no_slack_tokens_anywhere_in_the_stack():
    for p in STACK.rglob("*"):
        if p.is_file() and ".venv" not in p.parts and ".terraform" not in p.parts and p.suffix in {".tf", ".py", ".yaml", ".tpl", ".hcl", ".example", ".md"}:
            assert not re.search(r"xox[bpas]-[0-9A-Za-z]", p.read_text()), p
