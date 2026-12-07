---
title: On-Demand GPU Dev Box - Plan
type: feat
date: 2026-11-16
artifact_contract: ce-unified-plan/v1
artifact_readiness: implementation-ready
product_contract_source: ce-plan-bootstrap
execution: code
---

# On-Demand GPU Dev Box - Plan

## Goal Capsule

- **Objective:** A fourth self-contained OpenTofu stack, `stacks/devbox`, plus a Slack-driven session service, so each scientist can type `/gpu up`, get an 8×A100, 8×H100 or 1×H100 box in minutes with their persistent home directory attached, connect from anywhere with VS Code, and have the box terminated when they are done or idle. This replaces the always-on Voltage Park dev box.
- **Authority:** This plan > repo conventions. Requirements (R-IDs) win on product behavior; KTDs win on implementation mechanism. `stacks/purchase`, `stacks/runtime`, and the unmerged `stacks/fleet` are read-only reference patterns. Devbox must not depend on `stacks/fleet` or on any other stack's state.
- **Execution profile:** `execution: code` — HCL, a bash boot template, Python 3.14 Lambda code (stdlib + runtime boto3 only), two shell scripts, tests, and docs.
- **Stop conditions:** Never apply against a real AWS account, invoke a real Lambda, call the real Slack API, or launch a real instance. Verification is static: `tofu fmt/validate`, `tflint`, mocked plan-only `tofu test`, offline `pytest`, `ruff`, `shellcheck`, `bash -n`. Never commit `.tfvars`, Slack credentials, key material, state, or build artifacts. Surface a blocker if a provider argument or AWS API parameter named here does not validate against the locked provider schema or the bundled botocore.
- **Branching:** Build on a fresh branch from `main`, not from `feat/on-demand-gpu-fleet` (PR #4 is unmerged).
- **Tail ownership:** The executing workflow owns commits, PR, and CI.


## Revision log

**2026-12-01, build.** Implemented on `feat/on-demand-devbox`. Changes from the plan as reviewed:

- **Sizes and quota.** 8×A100 (p4d.24xlarge) added as the default size; sizes are a variable map with prices. The probe tests p4d.24xlarge and p5.4xlarge by default, takes aliases (`a100x8`, `h100x1`, `h100x8`, `all`), records `quota-skip` for types above the quota, can run on the default VPC before the stack exists, and has a `--summary` mode that applies the go/no-go rule.
- **All 16 proposed review fixes applied:** worker may retag only `devbox:superseded-at`/`devbox:home` on devbox volumes; AE6 rewritten (worker terminates on attach failure); explicit Deny on SSM parameter reads outside the registry; tick timeouts for launching, attaching, booting, terminating and expired move offers; adopt-by-tag before creating a home volume, admin alert on more than one; move progress driven by the tick with a 2-hour timeout; tick reconciles every session against real instance state; home volumes created encrypted, enforced in IAM; capacity blocks require a `devbox:allowed=true` tag (worker check and IAM); AttachVolume passes `Device` and no DeleteOnTermination; EventBridge Lambda permission; secret re-fetch throttled to once a minute; Budgets alert at break-even, laptop prerequisites, `should_escape` in the manifest, and teardown steps in the docs.
- **Recommended decisions taken:** go/no-go rule documented and computed by the probe summary; idle also warns on the box itself (`wall`); idle uses busy cores and network throughput, not aggregate CPU; the probe-instance reaper rule was dropped (the probe's own dead-man covers it); a zone move keeps the old volume as home until the moved box is ready; the setup runbook pins `resolved_ami_id` into `ami_id`.
- **Smaller changes:** registry key written to `/etc/ssh/devbox_keys` each boot (key rotation reaches existing homes); home top directory chowned every boot; a new ClientToken per launch attempt; the tick runs every 2 minutes (`tick_minutes`); docs live in `docs/devbox.md` rather than numbered runbooks (avoids colliding with PR #4); Lambda code in `lambda/src/devbox` with modules `config, slack, commands, registry, ingress, state, ec2ops, metrics, messages, engine, watcher, worker`; tagging follows the `model-additions` convention (Org, Team, Project=multi-scale-devbox, Environment) and the S3 backend.
- **G-family sizes added (2026-12-01):** the first probe rounds got `InsufficientInstanceCapacity` for every P type in every us-east-2 zone, so the stack gained `l40s` (g6e.4xlarge, 1×L40S) and `l40s4` (g6e.12xlarge, 4×L40S) for everyday work, with capacity blocks for A100/H100 work. G types count against the separate On-Demand G and VT quota (L-DB2E81BA, 0 in us-east-2 at the time); quota messages and the probe's quota check are per family. `default_size` stays `a100` until the G quota is granted.

**2026-12-07, capacity probe results.** `scripts/capacity-probe.sh --default-vpc` ran in us-east-2, availability mode, all three zones, from 2026-12-01 22:38 UTC to 2026-12-04 22:29 UTC. The Mac slept for part of the P run, so it covers 13 of 24 UTC hours; the L40S run covers all 24.

| Type | Attempts | Launched | Result |
|---|---|---|---|
| p4d.24xlarge (8×A100) | 87 | 0 | 86 `InsufficientInstanceCapacity`, 1 `InternalError` |
| p5.4xlarge (1×H100) | 87 | 0 | all `InsufficientInstanceCapacity` |
| g6e.4xlarge (1×L40S) | 136 | 81 (60%) | 58–61% in every zone; median 13 s to running, max 27 s |
| g6e.12xlarge (4×L40S) | 135 | 1 (1%) | the one success was in us-east-2c at 06:14 UTC |

1×L40S during the US workday (14:00–23:00 UTC): 8 of 42 (19%) on Thursday 2026-12-03, 25 of 31 (81%) on Friday 2026-12-04. Evenings and nights (00:00–13:00 UTC): 45 of 60 (75%).

- **On-demand P is a no-go** for dev boxes in us-east-2: zero launches in 174 attempts. A100/H100 work goes to capacity blocks, which is also how full training runs will get H100s (team call, 2026-12-02).
- **On-demand 4×L40S is a no-go:** 1 launch in 135 attempts.
- **On-demand 1×L40S is inconclusive.** At 60% overall, no zone meets the 80% bar, and the two workdays disagree. Shreyas agreed (2026-12-02) to use L40S for short dev runs if AWS can supply them. Before relying on it, probe `--types l40sx1` alone through more workdays, with the Mac awake.
- **G quota** (L-DB2E81BA) raised from 0 to 96 vCPUs in us-east-2 on 2026-12-02.
- **`default_size` stays `a100`** for now. It cannot launch on demand, but changing it waits on the 1×L40S result. Options if 1×L40S stays below the bar:
  - an On-Demand Capacity Reservation for one g6e.4xlarge (about $2,190/month; it uses 16 vCPUs of the G quota);
  - probing us-west-2, where the G quota is already 128;
  - capacity blocks for all GPU work.
- **Probe cost note:** g6e instances take about 7 minutes to terminate, so a round of six attempts takes about 40 minutes. EC2 does not bill an instance once it is shutting down. `caffeinate -i` does not stop a closed-lid Mac on battery from sleeping, which pauses the probe.

---

## Product Contract

### Summary

Add `stacks/devbox`. Terraform owns only the durable pieces: network, security group, IAM, a launch template, the session state table, the scientist registry, the snapshot policy, the Slack-facing Lambdas, and their schedules. Lambdas own everything that comes and goes: session instances, per-scientist home volumes, and zone moves. Scientists drive it all from Slack and connect over SSM Session Manager. A one-week capacity probe and a full runbook set ship alongside.

### Problem Frame

The scientists develop interactively on an always-on Voltage Park 8×H100 box with canned data, but they are not doing dev work all the time. The team rejected keeping Voltage Park for development. Moving to AWS on-demand p5 ($55.04/hr for p5.48xlarge in us-east-2) only makes sense if boxes run only while used. Total use under about 211 p5-hours a month (roughly 49 hours a week across all scientists) beats one always-on Voltage Park box. That requires three things the repo does not have:

- a self-service start/stop that does not involve `tofu apply`;
- state that survives terminating the instance;
- a guard against forgotten $55/hr boxes.

The repo's existing stacks cannot express this. `stacks/runtime` is welded to capacity blocks, and every stack treats instances as Terraform-owned. The account's On-Demand P instance quota was 0 vCPUs. A request for 384 was partly granted at 128 vCPUs, and a further increase was rejected (2026-11). 128 vCPUs fits one p4d.24xlarge (8×A100, 96 vCPUs), optionally alongside one p5.4xlarge, but not a p5.48xlarge (192). Break-even against Voltage Park on p4d ($21.96/hr) is about 528 box-hours a month.

### Requirements

**Sessions**

- R1. `/gpu up [size]` launches one on-demand instance for the calling scientist from a configurable size map: `a100` (p4d.24xlarge, the default while the quota is 128 vCPUs), `h100` (p5.48xlarge) and `small` (p5.4xlarge). It launches in the AZ of the scientist's home volume, attaches that volume, and DMs a "ready" message with connect instructions.
- R2. A scientist has at most one session at a time. Double-clicks, Slack retries, and Lambda redelivery never launch a second instance.
- R3. `/gpu down` terminates the scientist's instance; the home volume persists and detaches.
- R4. `/gpu status` shows the scientist's session: state, size, AZ, uptime, and approximate cost so far. Admins can list every session and stop anyone's.

**Capacity**

- R5. Launch failures are reported by cause, never as a generic error. The causes are quota exhausted (with who holds the running sessions), no capacity in the zone, and type not offered.
- R6. On no-capacity in the home zone, the scientist is offered a move to another zone that offers the type. A move happens only on their confirmation. It restores from a fresh snapshot of the detached volume, and the restored volume becomes their home. The old volume is kept for a retention period before deletion.
- R7. A scientist or admin can launch into a capacity block that an admin already bought, named by reservation ID. The service never buys a capacity block.

**Cost safety**

- R8. A box whose GPUs are idle for a configured period gets a Slack nudge with Snooze and Terminate-now buttons. Without a response it is terminated after a further grace period. Snoozes are bounded in length and count.
- R9. Every session has a maximum lifetime after which it is terminated, with warnings first.
- R10. No instance bills silently. An instance whose home volume never attaches or mounts terminates itself. A periodic reaper terminates instances with no matching session and alerts admins. Missing idle data alerts admins and never auto-terminates on its own.

**Data and access**

- R11. Each scientist has one persistent home volume (gp3, size per scientist) holding their home directory, environments, code, and SSH keys. Daily snapshots protect it.
- R12. A scientist connects from any network with their own AWS identity through an SSM Session Manager tunnel, using VS Code Remote-SSH. They can reach only their own box. GitHub access works through SSH agent forwarding or keys on their home volume.
- R13. The shared canned dataset is copied from S3 onto the instance's local NVMe at session start. The local NVMe scratch area is clearly marked as erased at termination.

**Security and ownership**

- R14. No secrets live in the repo, in OpenTofu state, in an AMI, in user_data, or in Lambda environment variables. Slack requests are authenticated by Slack signature verification.
- R15. Terraform state never contains session instances or home volumes. A `tofu apply` or `tofu destroy` of the stack never deletes scientist data.

**Operations**

- R16. A capacity probe measures, per AZ and time of day over about a week, whether a launch succeeds and how long it takes to be reachable. It tests p4d.24xlarge and p5.4xlarge by default; p5.48xlarge is one flag away and is recorded as quota-skip while the quota is below 192 vCPUs. Every probe instance has a dead-man termination.
- R17. Documentation covers setup (quota, Slack app, secret), scientist onboarding and offboarding, connecting, costs, capacity blocks, the zone move, and break-glass operation when Slack or the Lambdas are down.

### Acceptance Examples

- AE1. **Happy path.** Given alice has no session and her home volume is in us-east-2b, `/gpu up` acks within 3 s. One p5.48xlarge launches in us-east-2b with tags `Stack=devbox`, `Owner=alice`. Her volume attaches once the instance is running, the boot script mounts it at `/home/alice`, and she receives a "ready" DM. Covers R1, R11.
- AE2. **Duplicate request.** Given alice's session is `launching`, a second `/gpu up` (or a Slack retry of the first) launches nothing and replies with the current session state. Covers R2.
- AE3. **No capacity.** Given RunInstances in us-east-2b returns `InsufficientInstanceCapacity`, alice gets a DM offering a move to an offering zone, with Move / Cancel buttons. Only Move snapshots her detached volume, restores into the new zone, and launches there. Her session record then points at the new volume. Covers R5, R6.
- AE4. **Quota.** Given alice's a100 and bob's small sessions are running and the quota is 128 vCPUs, carol's `/gpu up` replies that the quota is in use by alice (8×A100) and bob (1×H100) and suggests `/gpu up small`. Nothing launches. Covers R5.
- AE5. **Idle.** Given bob's GPUs read below the idle threshold for the idle period, he gets a nudge. A Snooze click within the grace period defers termination. No click terminates the instance and DMs him. Covers R8.
- AE6. **Orphan.** Given AttachVolume fails, the worker terminates the instance and tells the scientist. Given the volume attaches but never appears on the box (or setup fails), the boot script shuts the box down (terminate on shutdown) and the scientist is told "boot failed". Either way the session is closed. Covers R10.
- AE7. **Destroy safety.** Given two scientists with home volumes and snapshots, `tofu destroy` removes the stack's resources but no `aws_ebs_volume` and no snapshots, because none are in state. Covers R15.

### Scope Boundaries

**Out of scope**

- A custom AMI. The stock AL2023 Deep Learning Base GPU AMI is used, pinned per apply.
- More than one session per scientist, and multi-instance or EFA distributed sessions.
- Buying capacity blocks from Slack, or any automated purchase.
- Managing scientists' AWS identities (IAM Identity Center or IAM users). The stack creates the access policy; attaching it is an admin step.
- Cost dashboards and AWS Budgets. The runbook recommends a Budgets alert; creating it is out of scope.
- A queue or reservation system for contended quota.
- Migrating home data off the Voltage Park box. A runbook step covers it; no tooling is built.

**Deferred to Follow-Up Work**

- A custom AMI with the team's toolchain preinstalled, to cut boot time. No secrets.
- An on-host idle shutdown timer as a second, faster idle layer.
- Self-service `/gpu up` into a capacity block without naming the reservation ID (block discovery by tag).
- A Fast Snapshot Restore option for zone moves, if restore warm-up proves too slow.

---

## Planning Contract

### Key Technical Decisions

- KTD1. **On-demand GPU boxes, launched only on request** (session-settled: user-directed — chosen over keeping Voltage Park for development alongside AWS: one platform, pay only while in use). Sizes come from a variable map: p4d.24xlarge `a100` is the default while the quota is 128 vCPUs (user-directed, 2026-12-01), with p5.48xlarge `h100` and p5.4xlarge `small` (session-settled: user-approved — a 1×H100 box at $6.88/hr covers light days). All draw from quota L-417A185B (96, 192 and 16 vCPUs).
- KTD2. **Persistent per-scientist home volume; the instance is disposable** (session-settled: user-directed — chosen over keeping state only in S3 and git: scientists keep a real home directory). Instances are terminated, never stopped. The home volume is attached after launch with DeleteOnTermination false (an existing volume cannot go in a launch template). The boot script finds it by EBS serial (volume ID) among the 8 instance-store NVMe disks.
- KTD3. **Lambdas own home volumes and sessions; Terraform owns the scientist registry and everything durable** (session-settled: user-directed — chosen over Terraform-owned volumes with admin-run moves, or Terraform-owned volumes with manual state reconciliation after each move: self-service moves stay clean and `tofu destroy` cannot delete data). Terraform writes one registry entry per scientist (username, UID, Slack user ID, volume size, preferred AZ, public SSH key, admin flag) as SSM String parameters. The worker Lambda creates the home volume on the scientist's first `/gpu up` and records the canonical volume ID in DynamoDB.
- KTD4. **Slack slash command plus Lambda for sessions; Terraform never owns instances** (session-settled: user-approved — chosen over scientists running `tofu apply`: no Terraform access needed to start a box). Two functions:
  - an `ingress` function behind a Lambda Function URL verifies, acks within 3 s, and async-invokes;
  - a `worker` function handles commands, EC2 events, and scheduled ticks.

  The split keeps the public endpoint's IAM to one `lambda:InvokeFunction` grant.
- KTD5. **Idleness, not uptime, drives nudges; nudge then auto-terminate unless snoozed** (session-settled: user-approved — chosen over uptime alerts and nudge-only: long training runs are legitimate, forgotten boxes are not). Mechanism:
  - An on-host systemd timer publishes one per-instance custom metric each minute: max GPU utilization across GPUs, plus CPU utilization, namespace `MultiScale/Devbox`, dimension `InstanceId`.
  - The worker's scheduled tick reads it and decides; Lambda logic, not CloudWatch alarms, owns termination.
  - This avoids the agent's per-GPU dimensions and the alarm-terminate restriction on metric math.
- KTD6. **Connect via SSM Session Manager, not EC2 Instance Connect Endpoint** (session-settled: user-approved — an IAM-authenticated tunnel from anywhere, chosen over public IP plus admin CIDR allowlisting). SSM was picked over the endpoint after research: the endpoint cuts every connection at 1 hour and allows 20 concurrent connections per VPC. VS Code Remote-SSH uses a ProxyCommand to `AWS-StartSSHSession`, and agent forwarding works through it. The scientist's public key comes from the registry into `~/.ssh/authorized_keys` on first boot.
- KTD7. **Zone moves: scientist-confirmed, from a fresh snapshot** (session-settled: user-approved — chosen over automatic moves: the home volume relocates, so the scientist decides). The move follows these steps:
  1. Snapshot the detached volume. A daily snapshot could be up to 24 h stale.
  2. `CreateVolume` in the target AZ with Provisioned Rate for Volume Initialization (default 300 MiB/s). Fast Snapshot Restore was rejected at $0.75 per snapshot-AZ-hour with a 5-per-Region cap.
  3. Tag the new volume with the DLM target tag and make it canonical.
  4. Tag the old volume `devbox:superseded-at`. The tick deletes it after `superseded_volume_retention_days`; the fresh move snapshot remains.
- KTD8. **Canned data in S3, copied to local NVMe at boot** (session-settled: user-approved — chosen over a copy inside every home volume: one source, fastest disk). The copy runs in the background after the home mount and writes a `.ready` sentinel. The "ready" DM does not wait for it. The DLAMI mounts instance store at `/opt/dlami/nvme`. The boot script verifies that mount and assembles its own only if absent.
- KTD9. **Capacity blocks: launch into a named, already-bought block only** (session-settled: user-approved — chosen over buying from Slack: purchases are non-refundable). `/gpu up block <cr-id>` launches with `InstanceMarketOptions.MarketType=capacity-block` and a reservation target. The worker checks the block's state, AZ, and instance type first. If the block's AZ differs from the home volume's, it offers a move.
- KTD10. **No secrets anywhere Terraform or git can see** (session-settled: user-approved — chosen over a custom AMI with GitHub keys baked in: GitHub access via SSH agent forwarding or keys on the home volume).
  - Slack signing secret and bot token live in one Secrets Manager secret. Terraform creates the container with no `aws_secretsmanager_secret_version`; an operator runs `put-secret-value`.
  - Lambda env vars carry only the secret ARN. `recovery_window_in_days = 0` is not used; the default window is kept and documented.
- KTD11. **Session state in DynamoDB with conditional writes; idempotency end to end.**
  - One on-demand table keyed by scientist holds session state, canonical home volume ID and AZ, nudge and snooze timestamps, and the pending-move record.
  - Every state transition is a conditional update.
  - RunInstances carries a `ClientToken` derived from the session record.
  - The worker's async invoke config sets `maximum_retry_attempts = 0`.
  - Slack retries (`X-Slack-Retry-Num`) are acked and dropped.
- KTD12. **Session lifecycle is event-driven plus a reconciling tick.**
  - An EventBridge rule on EC2 instance state changes for `Stack=devbox` instances invokes the worker: `running` attaches the volume, `terminated` closes the session.
  - An EventBridge Scheduler rule invokes the worker every 5 minutes for idle evaluation, max lifetime, capacity-block end warnings, orphan reaping, superseded-volume cleanup, and recovering any missed event.
  - Boot readiness is a `BootComplete=1` datapoint on the same custom metric namespace. Boot failure is the instance terminating itself while the session is `booting`.
- KTD13. **Public subnets, public IPv4, zero inbound rules, an S3 gateway endpoint, and no NAT.**
  - SSM needs only outbound HTTPS. A public IP (about $3.65/month while running) gives pip, conda, and GitHub egress without a NAT gateway (about $33/month per zone plus $0.045/GB).
  - The S3 gateway endpoint keeps canned-data copies free.
  - The launch template has no `network_interfaces` block, so the worker can pass `SubnetId` per launch.
- KTD14. **Tag-scoped least privilege, exact-set tested.** Every Lambda grant on instances, volumes, and snapshots is conditioned on `aws:ResourceTag/Stack = devbox` or `aws:RequestTag/Stack = devbox`.
  - The scientist access policy allows SSM sessions only where `ssm:resourceTag/Owner` equals the caller's `aws:PrincipalTag/devbox-user`. This works with IAM users and with Identity Center attributes for access control.
  - The instance role grants `AmazonSSMManagedInstanceCore`, plus three scoped grants:
    - `cloudwatch:PutMetricData` limited to the `MultiScale/Devbox` namespace;
    - `s3:GetObject`/`ListBucket` on the canned-data prefix;
    - `ssm:GetParameter` on the registry path.
  - It has nothing else: no EC2, no Slack.
  - Tests assert exact action sets, mirroring the fleet stack's least-privilege suite.
- KTD15. **Launch template pinned to an AMI resolved at apply time**, plus a `resolved_ami_id` output. This uses the SSM data source, not `resolve:ssm:` per launch, so a moving `latest` pointer cannot change the CUDA driver under a scientist's environments between sessions. An `ami_id` override is kept.
- KTD16. **Lambda code is stdlib-only Python 3.14 on arm64, packaged with `archive_file`.** Bolt for Python was rejected: its lazy listener re-verifies the 5-minute signature window on the async hop and needs a pip build step.
  - Signature verification is the documented v0 HMAC-SHA256 with a 300 s replay window and `hmac.compare_digest`. The handler decodes a base64 body first and reads headers case-insensitively.
  - The Function URL needs two `aws_lambda_permission` statements: `InvokeFunctionUrl` with auth type NONE, and `InvokeFunction` with `invoked_via_function_url = true`.
- KTD17. **Naming:** prefix `multi-scale-devbox`. Resources without `name_prefix` support (Lambda functions, their log groups, the secret, the DLM policy, the DynamoDB table, the SSM parameter path) use fixed names, which allows one devbox per region and account. That limit is stated in docs.

### High-Level Technical Design

Components and trust boundaries:

```mermaid
flowchart TB
  subgraph slack[Slack workspace]
    U[scientist: /gpu up, buttons]
  end
  subgraph tf["stacks/devbox (Terraform-owned)"]
    URL[Function URL, auth NONE] --> ING[ingress Lambda: verify signature, allowlist, ack]
    ING -->|async invoke| WK[worker Lambda]
    EB[EventBridge: EC2 state change, Stack=devbox] --> WK
    SCH[Scheduler: every 5 min] --> WK
    WK <--> DDB[(DynamoDB: sessions + canonical volume)]
    WK --> REG[(SSM params: scientist registry)]
    WK --> SEC[(Secrets Manager: Slack secret, value set out-of-band)]
    LT[launch template: pinned DLAMI, static boot script]
    DLM[DLM: daily snapshots by tag]
  end
  subgraph lambdaowned[Lambda-owned, never in state]
    I[session instance]
    V[(home volume per scientist)]
  end
  U --> URL
  WK -->|RunInstances from LT| I
  WK -->|Create/Attach/Snapshot| V
  DLM -.-> V
  I -->|PutMetricData idle + BootComplete| CW[(CloudWatch metrics)]
  CW --> WK
  WK -->|chat.postMessage| U
  LAP[scientist laptop: VS Code] -->|SSM AWS-StartSSHSession| I
  I -->|S3 gateway endpoint| S3[(canned data)]
```

Session state machine, with every transition a conditional write (KTD11):

```mermaid
stateDiagram-v2
  [*] --> idle_none
  idle_none --> launching: /gpu up (lock acquired)
  launching --> idle_none: quota / type-not-offered error
  launching --> move_offered: no capacity in home zone
  move_offered --> moving: scientist clicks Move
  move_offered --> idle_none: Cancel or offer expires
  moving --> launching: restored volume canonical
  launching --> attaching: EC2 running event
  attaching --> booting: AttachVolume ok
  attaching --> terminating: attach failed
  booting --> ready: BootComplete metric
  booting --> closed_failed: instance self-terminated (boot fail)
  ready --> terminating: /gpu down, idle grace elapsed, max lifetime, admin stop
  terminating --> idle_none: EC2 terminated event
  closed_failed --> idle_none: scientist notified
```

`/gpu up` happy path:

```mermaid
sequenceDiagram
  participant S as Scientist (Slack)
  participant I as ingress Lambda
  participant W as worker Lambda
  participant E as EC2
  participant B as Boot script
  S->>I: /gpu up
  I->>I: verify signature, allowlist
  I-->>W: async invoke
  I->>S: ack "starting..." (<3 s)
  W->>W: conditional lock, ensure home volume
  W->>E: RunInstances (LT, subnet in volume AZ, ClientToken, tags)
  E-->>W: running (EventBridge)
  W->>E: AttachVolume (DeleteOnTermination=false)
  B->>B: wait for device by serial, mount /home/user, NVMe, start canned-data copy
  B->>W: BootComplete metric (read on tick)
  W->>S: DM "ready" + connect snippet
```

### Output Structure

```text
stacks/devbox/
  main.tf                  # provider, locals (names, tags, registry)
  versions.tf              # tofu + aws + archive providers
  network.tf               # VPC, per-AZ public subnets, IGW, S3 gateway endpoint
  security.tf              # SG: no ingress, all egress
  iam_instance.tf          # instance role/profile
  iam_lambda.tf            # ingress + worker roles, scheduler + events roles
  iam_scientist.tf         # scientist access policy (attached by admins)
  launch_template.tf       # pinned AMI, metadata tags, static boot script
  state.tf                 # DynamoDB table, registry SSM params, Secrets Manager container
  snapshots.tf             # DLM policy
  lambda.tf                # archive, functions, URL + permissions, events, schedule, log groups
  outputs.tf
  variables.tf
  terraform.tfvars.example
  slack-app-manifest.yaml
  templates/
    user_data.sh.tpl
  lambda/
    devbox/                # stdlib-only package (ingress, worker, slack, ec2, state, idle)
    tests/                 # pytest, offline
    requirements-dev.txt   # pytest, moto (tests only)
  tests/
    devbox.tftest.hcl
scripts/
  capacity-probe.sh
  devbox-ssh-config.sh
```

The tree is a scope declaration; per-unit `Files` stay authoritative.

### Assumptions

- The quota stays at 128 vCPUs until a re-submitted request succeeds. `h100` launches return a quota error until then, which R5 reports with a pointer to `a100`.
- us-east-2 has at least two AZs that offer p5.48xlarge. `subnet_azs` defaults are set from a `DescribeInstanceTypeOfferings` check in the runbook, not hard-coded from memory.
- The DLAMI's SSM Agent is current enough for `AWS-StartSSHSession` (research found agent 3.3.x; the minimum is 2.3.672.0).

---

## Implementation Units

### Unit Index

| U-ID | Title | Key files | Depends on |
|---|---|---|---|
| U1 | Stack scaffold and network | `stacks/devbox/{versions,main,network,security,variables}.tf`, tests | — |
| U2 | Capacity probe script | `scripts/capacity-probe.sh` | U1 |
| U3 | Instance role, launch template, boot script | `iam_instance.tf`, `launch_template.tf`, `templates/user_data.sh.tpl` | U1 |
| U4 | Durable state: registry, sessions, secret, snapshots | `state.tf`, `snapshots.tf` | U1 |
| U5 | Lambda core: Slack verify, ingress, command routing | `lambda/devbox/{ingress,slack,commands}.py`, tests | U4 |
| U6 | Session engine: launch, attach, volumes, moves, blocks | `lambda/devbox/{worker,ec2ops,state}.py`, tests | U5 |
| U7 | Watcher: idle, lifetime, reaper, cleanup | `lambda/devbox/idle.py`, tests | U6 |
| U8 | Lambda and event wiring in Terraform | `lambda.tf`, `iam_lambda.tf` | U3, U4, U7 |
| U9 | Scientist access policy and connect helper | `iam_scientist.tf`, `scripts/devbox-ssh-config.sh`, `slack-app-manifest.yaml` | U3 |
| U10 | Docs, runbooks, repo tooling | `README.md`, `docs/runbooks.md`, `.pre-commit-config.yaml`, `.gitignore` | U1–U9 |

### U1. Stack scaffold and network

- **Goal:** A valid `stacks/devbox` root with per-AZ public subnets, an S3 gateway endpoint, a no-ingress security group, and the scientist registry variable.
- **Requirements:** R12, R15; enables all. Cites KTD13, KTD17.
- **Dependencies:** none.
- **Files:** `stacks/devbox/versions.tf`, `stacks/devbox/main.tf`, `stacks/devbox/network.tf`, `stacks/devbox/security.tf`, `stacks/devbox/variables.tf`, `stacks/devbox/terraform.tfvars.example`, `stacks/devbox/tests/devbox.tftest.hcl`, `stacks/devbox/.terraform.lock.hcl`.
- **Approach:**
  1. Copy the version pins and commented backend/encryption blocks from `stacks/runtime/versions.tf` with state key `multi-scale/devbox/terraform.tfstate`. Add `hashicorp/archive` to `required_providers` now, so the lock file is generated once (multi-platform `tofu providers lock`).
  2. Locals: `name_prefix = "multi-scale-devbox"`; tags `Project=multi-scale`, `Stack=devbox`, `ManagedBy=opentofu`, merged with `var.tags`.
  3. Network mirrors `stacks/fleet/network.tf` (one public subnet per `subnet_azs` suffix), plus an `aws_vpc_endpoint` of type Gateway for S3 on the public route table.
  4. Security group: no ingress rules at all, allow-all egress. This diverges from the house EIC pattern, with a comment citing KTD6.
  5. `scientists` variable: a map keyed by username. Each value carries `uid`, `slack_user_id`, `home_volume_gib`, `preferred_az_suffix`, `ssh_public_key`, `admin`. Validations:
     - username matches `^[a-z_][a-z0-9_-]{0,30}$`;
     - UIDs are unique and in 2000–59999;
     - Slack IDs match `^[UW][A-Z0-9]+$`;
     - volume size is 100–16384;
     - `preferred_az_suffix` is in `subnet_azs`;
     - the public key starts with `ssh-ed25519 ` or `ssh-rsa `.
  6. Scalar variables with validations: `region`, `vpc_cidr`, `subnet_azs` (non-empty), `canned_data_bucket` and `canned_data_prefix` (the fleet's bucket and prefix validations), `tags`.
- **Patterns to follow:** `stacks/fleet/{main,network,variables}.tf` (section banners, validation shapes), `stacks/fleet/security.tf` (standalone rule resources).
- **Test scenarios:**
  - Default `subnet_azs` → one subnet per AZ suffix, `map_public_ip_on_launch = true`.
  - S3 gateway endpoint planned with service `com.amazonaws.<region>.s3` and attached to the public route table.
  - Security group has zero ingress rules and one allow-all egress rule.
  - Two scientists with the same UID → expect_failures on `var.scientists` (red-proof first).
  - Username `Alice!` → expect_failures.
  - `preferred_az_suffix = "z"` not in `subnet_azs` → expect_failures.
  - Public key `not-a-key` → expect_failures.
  - Empty `scientists = {}` is valid (stack with no scientists plans cleanly).
- **Verification:** `tofu validate`, `tflint`, and the U1 runs pass; `pre-commit run` green.

### U2. Capacity probe script

- **Goal:** Measure p5 launch success and time-to-reachable per AZ before scientists depend on it.
- **Requirements:** R16.
- **Dependencies:** U1 (needs the stack's subnets; the operator applies U1 for real before running it).
- **Files:** `scripts/capacity-probe.sh`.
- **Approach:**
  1. Follow `scripts/generate-key.sh` structure: header usage, `set -euo pipefail`, small functions, errors to stderr with a remediation line.
  2. Inputs are flags for instance type, AZ list, a subnet-per-AZ map (from `tofu output`), mode `availability|reachable`, and the CSV output path.
  3. Every launch sets user_data `shutdown -h +15` with `--instance-initiated-shutdown-behavior terminate` (the dead-man). Instances are tagged `Stack=devbox-probe`.
  4. `availability` mode terminates as soon as the instance reaches `running` (about $1–2 per success). `reachable` mode waits for SSM `PingStatus=Online` and records seconds to running and to SSM-reachable.
  5. Each attempt appends one CSV row: timestamp, AZ, type, result (`ok|ICE|quota|unsupported|other:<code>`), seconds to running, seconds to reachable.
  6. A `trap` on EXIT terminates any instance the script launched.
  7. It refuses to run when any `Stack=devbox` instance exists, so it never competes with scientists for quota.
- **Execution note:** shellcheck-clean is the proof; there is no AWS-free way to run it. Add a `--dry-run` flag that prints the planned `aws` calls, and use it as the smoke test.
- **Test scenarios:**
  - `--dry-run` with two AZs prints one `run-instances` call per AZ, each with the dead-man user_data and `Stack=devbox-probe` tag.
  - Missing subnet for a listed AZ → exits nonzero with a remediation message.
  - Unknown mode → exits nonzero.
- **Verification:** `shellcheck` and `bash -n` clean; dry-run output matches the scenarios.

### U3. Instance role, launch template, boot script

- **Goal:** A launch template that boots a session instance into a ready, mounted, metric-publishing dev box, or terminates itself loudly.
- **Requirements:** R1, R10, R11, R12, R13, R14. Cites KTD2, KTD5, KTD6, KTD8, KTD14, KTD15.
- **Dependencies:** U1.
- **Files:** `stacks/devbox/iam_instance.tf`, `stacks/devbox/launch_template.tf`, `stacks/devbox/templates/user_data.sh.tpl`, `stacks/devbox/outputs.tf`, tests.
- **Approach:**
  1. Instance role and profile (`name_prefix`). Attach `AmazonSSMManagedInstanceCore` through `aws_iam_role_policy_attachment`. Add standalone policies per KTD14 for metrics, canned-data read, and registry read.
  2. Launch template:
     - `image_id` from the SSM data source, with `var.ami_id` override (KTD15);
     - no instance type (the worker supplies it) and no `network_interfaces`;
     - security group;
     - instance profile;
     - `instance_initiated_shutdown_behavior = "terminate"`;
     - metadata options: `http_tokens = required`, hop limit 2 (docker on the box), `instance_metadata_tags = enabled`;
     - encrypted gp3 root with delete-on-termination;
     - static user_data rendered once;
     - `tag_specifications` for instance and volume with `Stack=devbox`;
     - `update_default_version = true`.
  3. Boot script, `set -Eeuo pipefail` plus ERR trap. Its `fail()` writes the login marker, prints FATAL, and runs `shutdown -h now`. Steps:
     1. Read the instance's `Owner` and `devbox:home-volume` tags from IMDS.
     2. Fetch the owner's registry entry from SSM.
     3. Create the OS user with the fixed UID/GID.
     4. Wait up to 10 minutes for `/dev/disk/by-id/*Elastic_Block_Store*<vol-id-without-hyphen>*`; resolve to the NVMe device by serial, never by order.
     5. `mkfs.xfs` only when `blkid` finds no filesystem.
     6. Mount at `/home/<user>` with the `chattr +i` empty-mountpoint guard (`stacks/runtime/fsx.tf` idiom); grow the filesystem online.
     7. Write `authorized_keys` only if absent.
     8. Verify `/opt/dlami/nvme` is mounted (assemble the instance store at that path if not); create `/opt/dlami/nvme/scratch/<user>` with a login banner "erased at termination".
     9. Start a background `aws s3 sync` of the canned data to `/opt/dlami/nvme/canned`, with a `.ready` sentinel.
     10. Install the idle-metric systemd timer: max GPU utilization from `nvidia-smi` plus CPU utilization from `/proc/stat`, one `put-metric-data` per minute.
     11. Publish `BootComplete=1`.
  4. Outputs: `launch_template_id`, `resolved_ami_id`, `instance_profile_arn`, `subnet_ids_by_az`.
- **Execution note:** Render the template and prove `bash -n` cleanliness before wiring assertions (the fleet U4 lesson). Exercise the device-wait and mkfs-guard logic in a sandboxed bash harness with fake `/dev/disk/by-id` symlinks and stubbed `blkid`/`mkfs`.
- **Patterns to follow:** `stacks/fleet/templates/user_data.sh.tpl` (strict mode, ERR trap, `fail()`), `stacks/runtime/fsx.tf` (mount guard, fstab idempotency), `stacks/fleet/instance.tf` (SSM AMI, metadata options), `stacks/fleet/iam.tf` (standalone policies, exact-set tests).
- **Test scenarios:**
  - Launch template has `instance_initiated_shutdown_behavior = "terminate"`, `http_tokens = "required"`, `instance_metadata_tags = "enabled"`, and no `network_interfaces`.
  - Default AMI comes from the AL2023 base GPU SSM path; with `ami_id` set, zero SSM data sources are planned.
  - Instance role policy actions equal exactly the KTD14 set; `PutMetricData` carries a `cloudwatch:namespace = MultiScale/Devbox` condition.
  - The registry-read grant is scoped to the `/multi-scale-devbox/scientists/*` parameter path, not `*`.
  - Rendered user_data contains no registry values and no Slack strings (static script).
  - Harness: a fake device with an existing filesystem → no mkfs. A blank fake device → mkfs once. No device within the timeout → `fail()` path, which calls the stubbed `shutdown`.
- **Verification:** suite green; `bash -n` and `shellcheck` clean on the rendered script; harness cases pass.

### U4. Durable state: registry, sessions, secret, snapshots

- **Goal:** Terraform-owned state containers the Lambdas read and write, and the snapshot policy.
- **Requirements:** R2, R11, R14, R15. Cites KTD3, KTD10, KTD11.
- **Dependencies:** U1.
- **Files:** `stacks/devbox/state.tf`, `stacks/devbox/snapshots.tf`, tests.
- **Approach:**
  1. One SSM String parameter per scientist at `/multi-scale-devbox/scientists/<username>`, holding JSON from the `scientists` map. Public keys and Slack IDs are not secrets.
  2. DynamoDB table `multi-scale-devbox-sessions`: pay-per-request, partition key `username`, point-in-time recovery on, deletion protection on.
  3. `aws_secretsmanager_secret` `multi-scale-devbox/slack`. Never declare `aws_secretsmanager_secret_version`. Comment why, citing KTD10.
  4. DLM policy targeting `devbox:home = true`: daily at a configurable UTC time, age-based retention (`snapshot_retention_days`, default 14), copying tags.
- **Test scenarios:**
  - One registry parameter per scientist, type `String`, value JSON-decodes to that scientist's fields.
  - Removing a scientist from the map removes only their parameter.
  - DynamoDB table has PITR and deletion protection enabled.
  - No `aws_secretsmanager_secret_version` resource exists in the plan.
  - DLM retention is age-based (`interval` and `interval_unit`), not count-based.
  - `snapshot_retention_days = 0` → expect_failures.
- **Verification:** suite green.

### U5. Lambda core: Slack verify, ingress, command routing

- **Goal:** A public entry point that rejects everything Slack did not sign, acks within 3 s, and hands work to the worker.
- **Requirements:** R2, R4, R14. Cites KTD4, KTD11, KTD16.
- **Dependencies:** U4 (state shapes).
- **Files:** `stacks/devbox/lambda/devbox/__init__.py`, `stacks/devbox/lambda/devbox/slack.py`, `stacks/devbox/lambda/devbox/ingress.py`, `stacks/devbox/lambda/devbox/commands.py`, `stacks/devbox/lambda/tests/test_slack.py`, `stacks/devbox/lambda/tests/test_ingress.py`, `stacks/devbox/lambda/requirements-dev.txt`.
- **Approach:**
  1. `slack.py`: verify signatures (base64 decode first, case-insensitive headers, 300 s window). Fetch the secret once per cold start and re-fetch once when verification fails, to handle rotation. Post with stdlib `urllib`: `chat.postMessage` to a user ID, `chat.update`, and `response_url` posting.
  2. `commands.py` parses `/gpu up [small|block <cr-id>]`, `down`, `status`, `status all`, `down @user` (admin), and `help`. It is pure, with no I/O.
  3. `ingress.py` handles a Function URL v2 event:
     1. Verify the signature.
     2. Drop requests carrying `X-Slack-Retry-Num`, returning 200.
     3. Check `team_id` and `api_app_id`.
     4. Map `user_id` to a scientist through the registry, cached per container.
     5. Answer `help` inline.
     6. Async-invoke the worker with a normalized command, then return an ephemeral ack.
     7. Block-action payloads are verified the same way and forwarded.
     8. Never return 5xx to Slack; errors become ephemeral text.
- **Execution note:** Proof-first for verification: write the fixture-signed request tests and observe them fail before implementing.
- **Test scenarios:**
  - Valid signature over a urlencoded body → 200 and one worker invoke with the normalized command.
  - Same body with a base64 flag → verified after decoding.
  - Tampered body → 401-equivalent ephemeral rejection, no invoke.
  - Timestamp 301 s old → rejected. Timestamp 299 s old → accepted.
  - Headers in mixed case → still verified.
  - `X-Slack-Retry-Num: 1` → 200, no invoke.
  - Unknown Slack user → ephemeral "not registered", no invoke.
  - A non-admin's `down @bob` → rejected.
  - `/gpu up block cr-123` → parsed with reservation ID. `/gpu up block` with no ID → usage error.
  - Secret fetch fails → ephemeral "service misconfigured", no invoke.
- **Verification:** `pytest` and `ruff` green offline.

### U6. Session engine: launch, attach, volumes, moves, blocks

- **Goal:** The worker's command and event handlers that drive the KTD11 state machine.
- **Requirements:** R1–R7, R10, R11, R15. Cites KTD2, KTD3, KTD7, KTD9, KTD11, KTD12.
- **Dependencies:** U5.
- **Files:** `stacks/devbox/lambda/devbox/worker.py`, `stacks/devbox/lambda/devbox/ec2ops.py`, `stacks/devbox/lambda/devbox/state.py`, `stacks/devbox/lambda/tests/test_worker_up.py`, `stacks/devbox/lambda/tests/test_worker_events.py`, `stacks/devbox/lambda/tests/test_moves.py`.
- **Approach:**
  1. `state.py` wraps the DynamoDB conditional transitions (one function per KTD11 edge), with conflict mapped to a typed "already in progress" result.
  2. `/gpu up`:
     1. Acquire the lock (`idle_none → launching`).
     2. Ensure the home volume exists. On first use, create it in the preferred AZ with tags `Stack=devbox`, `Owner`, `devbox:home=true`, and gp3 size from the registry.
     3. RunInstances from the launch template's `$Default` version, with `SubnetId` in the volume's AZ, the instance type for the size, a `ClientToken` of the session ID, and tags `Owner` and `devbox:home-volume`.
     4. Map `InsufficientInstanceCapacity`, `VcpuLimitExceeded` / `InstanceLimitExceeded`, and `Unsupported` to the R5 messages.
     5. botocore retries are capped so ICE is not silently retried.
  3. Quota message: list the running sessions from the table with their sizes.
  4. Move:
     1. On ICE, write a pending-move record with a 15-minute TTL and DM Move/Cancel buttons naming the offering zones.
     2. On Move, snapshot the detached volume, wait for completion (re-entrant across ticks, not one long invocation), and create a volume in the target AZ with `VolumeInitializationRate`.
     3. Swap the canonical volume, tag the old one `devbox:superseded-at`, and retry the launch.
     4. Reject a stale or replayed Move.
  5. Capacity block: before launching, describe the reservation and require state `active`, matching instance type, and the volume's AZ (else offer a move). Refuse with less than 1 h before its 11:00 UTC termination.
  6. EC2 `running` event → AttachVolume with DeleteOnTermination false (`attaching → booting`). An attach failure terminates the instance and DMs.
  7. EC2 `terminated` event → close the session and DM, distinguishing boot failure (terminated while `booting`) from a normal stop.
  8. `/gpu down` → `terminating` and TerminateInstances.
  9. `status` reads the table and computes cost from a size→rate map (env var).
- **Execution note:** Implement the state transitions test-first against a moto DynamoDB table. Use botocore `Stubber` for EC2 calls where moto cannot model p5 types or capacity blocks.
- **Test scenarios:**
  - Covers AE1. Up with no volume → CreateVolume in the preferred AZ, then RunInstances with the subnet in that AZ, `ClientToken` equal to the session ID, and `Owner` and `devbox:home-volume` tags; state `launching`.
  - Covers AE2. Second up while `launching` → no RunInstances; reply names the current state.
  - Up while the previous instance is `terminating` → "still shutting down, try again in a few minutes"; no launch.
  - Covers AE3. ICE → state `move_offered`, pending-move record written, DM with Move/Cancel. Move → CreateSnapshot of the detached volume, CreateVolume in the target AZ with `VolumeInitializationRate`, canonical volume swapped, old volume tagged superseded.
  - Move clicked after the TTL → rejected, no snapshot.
  - Move clicked twice → one snapshot.
  - Move, Snooze, or Terminate-now clicked by a Slack user who does not own the session and is not an admin → rejected, no state change.
  - Covers AE4. `VcpuLimitExceeded` with two sessions running → message names both owners and sizes; state back to `idle_none`.
  - `Unsupported` for p5.4xlarge in an AZ → message suggests `/gpu up` without `small`.
  - Block launch with reservation state `scheduled` → refused. With the block's AZ different from the volume's → move offered. With 30 minutes before termination → refused.
  - `running` event → AttachVolume called with the canonical volume; a `VolumeInUse` failure → TerminateInstances and DM.
  - Covers AE6. `terminated` event while `booting` → DM "boot failed — see console output"; session closed.
  - `terminated` event for an instance with no session row → ignored (the reaper owns strays).
- **Verification:** `pytest` and `ruff` green offline; every state transition has a passing test.

### U7. Watcher: idle, lifetime, reaper, cleanup

- **Goal:** The scheduled tick that enforces cost safety and reconciles drift.
- **Requirements:** R8, R9, R10, R6 (superseded cleanup). Cites KTD5, KTD7, KTD12.
- **Dependencies:** U6.
- **Files:** `stacks/devbox/lambda/devbox/idle.py`, `stacks/devbox/lambda/tests/test_idle.py`, `stacks/devbox/lambda/tests/test_reaper.py`.
- **Approach:**
  1. **Idle** uses `GetMetricData` for each `ready` session. Idle means max GPU utilization below `idle_gpu_threshold_pct` (default 5) and CPU below `idle_cpu_threshold_pct` (default 10) for `idle_minutes` (default 60). Then:
     1. Nudge once with Snooze (`snooze_minutes`, default 120, at most `max_snoozes`, default 3) and Terminate-now buttons.
     2. Terminate after `idle_grace_minutes` (default 30) without a snooze.
     3. All nudge, snooze, and terminate transitions are conditional writes, so a click races safely with the tick.
  2. **Missing data:** no datapoints for 15 minutes on a `ready` session → admin DM once, no termination.
  3. **Lifetime:** warn at T-60 and T-15 minutes before `max_session_hours` (default 48); terminate at the limit. Capacity-block sessions also get T-60 and T-15 warnings before 11:00 UTC on the block end date.
  4. **Reaper:** for any `Stack=devbox` instance not matching a live session, or stuck in `launching`/`attaching` past 20 minutes: terminate it and DM admins. Probe instances (`Stack=devbox-probe`) older than 30 minutes are also terminated.
  5. **Readiness:** a `BootComplete` datapoint for a `booting` session moves it to `ready` and sends the ready DM with the connect snippet.
  6. **Cleanup:** delete volumes tagged `devbox:superseded-at` older than `superseded_volume_retention_days` (default 14); their move snapshots remain.
- **Execution note:** Drive each rule from a frozen clock and fixture metric series; prove the race cases (snooze vs terminate) with interleaved conditional writes on moto.
- **Test scenarios:**
  - Covers AE5. 60 idle minutes → one nudge DM; a second tick → no second nudge.
  - Snooze within grace → no termination until the snooze expires. A fourth snooze → rejected with "snooze limit reached".
  - Grace elapsed without snooze → TerminateInstances, DM.
  - Snooze click arriving after termination was already claimed → reply "already terminating", no state regression.
  - GPU 0% but CPU 80% (data prep) → not idle.
  - No datapoints for 15 minutes → one admin DM, no termination.
  - Session at 47 h → warning. At 48 h → terminated.
  - Block session at 10:00 UTC on the end date → T-60 warning.
  - Untagged-session instance with `Stack=devbox` → terminated and admins notified.
  - Instance stuck in `attaching` for 25 minutes → terminated.
  - Probe instance aged 40 minutes → terminated.
  - Superseded volume at 15 days → deleted; at 13 days → kept.
  - `BootComplete` seen → `ready` and ready DM sent once.
- **Verification:** `pytest` and `ruff` green offline.

### U8. Lambda and event wiring in Terraform

- **Goal:** Deploy the two functions, the public URL, the EC2 event rule, the schedule, and least-privilege roles.
- **Requirements:** R2, R10, R14, R15. Cites KTD4, KTD11, KTD12, KTD14, KTD16.
- **Dependencies:** U3, U4, U7.
- **Files:** `stacks/devbox/lambda.tf`, `stacks/devbox/iam_lambda.tf`, `stacks/devbox/outputs.tf`, tests.
- **Approach:**
  1. `archive_file` over `lambda/devbox/` (tests and dev requirements excluded).
  2. Two `aws_lambda_function` resources: `python3.14`, `arm64`, explicit log groups with `log_retention_days` created before the functions, and reserved concurrency only when the account allows.
  3. Env vars carry ARNs, table and parameter names, the launch template ID, subnet-by-AZ JSON, the size→type and size→rate maps, and the idle and lifetime settings. No secret values.
  4. Function URL (auth NONE) plus the two `aws_lambda_permission` statements from KTD16.
  5. `aws_lambda_function_event_invoke_config` for the worker with zero retries.
  6. EventBridge rule on EC2 instance state change filtered to `running`/`terminated`. The worker filters `Stack=devbox` by tag lookup, since state-change events carry no tags.
  7. `aws_scheduler_schedule` `rate(5 minutes)` with its own invoke role.
  8. The ingress role allows only `lambda:InvokeFunction` on the worker, `secretsmanager:GetSecretValue` on the one secret, `ssm:GetParameter(s)ByPath` on the registry path, and logs.
  9. The worker role allows:
     - `ec2:RunInstances` on the template, subnets, SG, image, `instance/*`, `volume/*`, and `network-interface/*`, with `aws:RequestTag/Stack=devbox` on instance and volume, plus capacity-reservation;
     - `ec2:CreateTags` only with `ec2:CreateAction` in RunInstances, CreateVolume, or CreateSnapshot;
     - `ec2:CreateVolume`/`CreateSnapshot` requiring the request tag;
     - `ec2:AttachVolume`/`TerminateInstances`/`DeleteVolume` requiring the resource tag;
     - Describe actions on `*`;
     - `iam:PassRole` on the instance role with `iam:PassedToService=ec2.amazonaws.com`;
     - DynamoDB on the one table;
     - `cloudwatch:GetMetricData`;
     - the secret;
     - the registry path;
     - logs.
- **Test scenarios:**
  - Function URL `authorization_type = "NONE"`; exactly two permissions, one `lambda:InvokeFunctionUrl` and one `lambda:InvokeFunction` with `invoked_via_function_url = true`.
  - Worker event invoke config `maximum_retry_attempts = 0`.
  - No Lambda environment variable value matches a Slack token or secret pattern; the secret appears only as an ARN.
  - Ingress role action set equals exactly `{lambda:InvokeFunction, secretsmanager:GetSecretValue, ssm:GetParameter, ssm:GetParametersByPath, logs:CreateLogStream, logs:PutLogEvents}`.
  - Every worker statement with `TerminateInstances`, `AttachVolume`, or `DeleteVolume` carries an `aws:ResourceTag/Stack = devbox` condition.
  - `iam:PassRole` resource equals the instance role ARN only, with the `PassedToService` condition.
  - Schedule expression `rate(5 minutes)`.
  - Log groups exist with retention set; both functions `depends_on` them.
- **Verification:** suite green; `tflint` clean; `tofu validate` with the archive provider locked.

### U9. Scientist access policy and connect helper

- **Goal:** Scientists can open an SSM SSH tunnel to their own box only, and VS Code connects with one config block.
- **Requirements:** R12. Cites KTD6, KTD14.
- **Dependencies:** U3.
- **Files:** `stacks/devbox/iam_scientist.tf`, `scripts/devbox-ssh-config.sh`, `stacks/devbox/slack-app-manifest.yaml`, tests.
- **Approach:**
  1. Customer-managed policy `multi-scale-devbox-scientist`. It allows:
     - `ssm:StartSession` on `instance/*` where `ssm:resourceTag/Owner` equals `${aws:PrincipalTag/devbox-user}`, and on the `AWS-StartSSHSession` document;
     - `ssm:TerminateSession`/`ResumeSession` on the caller's own sessions;
     - `ec2:DescribeInstances` on `*`.
  2. An admin attaches the policy and sets the principal tag. The runbook documents both IAM users and Identity Center.
  3. `devbox-ssh-config.sh <username>` prints an `~/.ssh/config` Host block:
     - `ProxyCommand` resolving the scientist's running instance ID by tag, then `aws ssm start-session --document-name AWS-StartSSHSession`;
     - `ForwardAgent yes`, `ServerAliveInterval 30`.
  4. The Slack app manifest declares the slash command, interactivity URL placeholder, scopes `commands` and `chat:write`, App Home messages, and socket mode and token rotation off. It contains no secrets.
- **Test scenarios:**
  - The scientist policy's `StartSession` statement on instances carries exactly the `ssm:resourceTag/Owner` = `${aws:PrincipalTag/devbox-user}` condition.
  - The policy grants no `ec2:` action other than `DescribeInstances`, and no `ec2-instance-connect:` actions.
  - `devbox-ssh-config.sh alice` output contains `ProxyCommand` with `AWS-StartSSHSession`, `ForwardAgent yes`, and no key paths.
  - The manifest parses as YAML (`check-yaml` hook) and contains no `xoxb-`/`xoxp-` strings.
- **Verification:** suite green; `shellcheck` clean.

### U10. Docs, runbooks, repo tooling

- **Goal:** An admin can stand the system up and a scientist can use it without reading code.
- **Requirements:** R17; documents R1–R16.
- **Dependencies:** U1–U9.
- **Files:** `README.md`, `docs/runbooks.md`, `docs/admin-access.md`, `stacks/devbox/terraform.tfvars.example`, `.pre-commit-config.yaml`, `.gitignore`.
- **Approach:**
  1. README: a devbox section with a scientist quickstart (`/gpu up` → paste the SSH config → VS Code). Add a spend-table row with three items:
     - the p5 meter while sessions run ($55.04/hr; $6.88/hr small);
     - home volumes and snapshots billing continuously;
     - Secrets Manager $0.40/month.
     Also a repo-layout entry and the test-count line.
  2. Runbooks, numbered after the highest existing section on `main` at implementation time:
     - setup: quota (L-417A185B, 192 vCPU per p5), Slack app from the manifest, `put-secret-value`, applying U1 and running the probe;
     - onboarding: registry entry, principal tag, first session formats the volume, Voltage Park home-data copy;
     - offboarding: stop the session, take a manual final snapshot outside DLM retention, delete the volume only by explicit step;
     - connecting and VS Code (run long jobs in tmux; laptop sleep drops the shell, not the box);
     - the zone move;
     - capacity blocks: buy with the purchase stack pinned to a home AZ, then `/gpu up block <cr-id>`, mindful of the 11:00 UTC end;
     - costs and a recommended AWS Budgets alert;
     - break-glass: terminate by `Stack=devbox,Owner=x` tag with the CLI.
  3. `docs/admin-access.md`: note that devbox instances carry `Project=multi-scale` too, so the sample admin policy reaches them, and point scientists at the devbox policy instead.
  4. Pre-commit: add `ruff`, `shellcheck`, and a secret scanner (gitleaks) that catches Slack tokens, which `detect-private-key` does not.
  5. `.gitignore`: add `__pycache__/`, `*.pyc`, `.venv/`, `.pytest_cache/`, the archive output path, and `.env`.
- **Test scenarios:** Test expectation: none — documentation and tooling unit. Review checklist instead:
  - every runbook topic above has a heading;
  - every variable has a commented tfvars entry;
  - spend-table row present;
  - no placeholder text;
  - links resolve;
  - `pre-commit run --all-files` green with the new hooks.
- **Verification:** `pre-commit run --all-files` green; a cold read of the quickstart reaches a working `/gpu up` without opening code.

---

## Verification Contract

| Gate | Command | Applies to | Proves |
|---|---|---|---|
| Format | `tofu fmt -check -recursive` | U1, U3, U4, U8, U9 | style |
| Static validity | `tofu init -backend=false && tofu validate` in `stacks/devbox` | HCL units | schema correctness, including archive provider |
| Lint | `tflint` in `stacks/devbox` | HCL units | provider-aware mistakes |
| Plan tests | `tofu test` in `stacks/devbox` (mocked, plan-only) | U1, U3, U4, U8, U9 | validations, least privilege, no secrets in config |
| Python tests | `python3 -m pytest stacks/devbox/lambda/tests` (offline; moto + Stubber) | U5, U6, U7 | signature, state machine, races, idle rules |
| Python lint | `ruff check stacks/devbox/lambda` | U5–U7 | code quality |
| Shell | `shellcheck` on `scripts/*.sh` and the rendered boot script; `bash -n` | U2, U3, U9 | scripts parse and lint clean |
| Boot harness | sandboxed bash harness for device wait and mkfs guard | U3 | no-reformat and self-terminate paths |
| Hooks | `pre-commit run --all-files` | all | repo gates incl. secret scan |

No gate touches AWS or Slack. The existing purchase (7), runtime (26), and, if merged by then, fleet (53) suites must stay green. Post-merge operator verification is the runbook's first-session checklist plus one week of probe data.

---

## Definition of Done

- U1–U10 implemented; every Verification Contract gate green locally.
- AE1–AE6 each covered by a passing pytest; AE7 covered by a plan test asserting no `aws_ebs_volume` and no `aws_instance` in the stack's configuration.
- No secret values anywhere: `tofu test` asserts it for Lambda env; the secret scanner is green; `aws_secretsmanager_secret_version` absent.
- Runbooks and README complete per U10's checklist; spend-table row present.
- No dead or experimental code from abandoned approaches left in the diff.

---

## System-Wide Impact

- **Shared quota.** L-417A185B covers every P family in the account, so devbox sessions and any on-demand P use elsewhere compete for the same 384 vCPUs. Capacity-block instances from `stacks/runtime` do not count against it.
- **Shared `Project=multi-scale` tag.** The house admin policy in `docs/admin-access.md` scopes by `Project` alone, which would match devbox instances too. Devbox grants scope by `Stack=devbox` plus `Owner` (KTD14); U10 notes the difference in `docs/admin-access.md`.
- **Data lifecycle outside state.** Home volumes, move snapshots, and superseded volumes are created and deleted by the worker, not Terraform (KTD3, R15). Offboarding, retention, and break-glass deletion are runbook procedures, not `tofu destroy` side effects.
- **Region-wide Session Manager preferences.** The idle and max-duration settings live in the account's `SSM-SessionManagerRunShell` document and affect every Session Manager user in us-east-2, not only devbox.
- **A public HTTPS endpoint.** The Function URL is the repo's first internet-facing entry point. Slack signature verification is its only authentication (KTD16), and the ingress role's tiny grant set limits what a bypass could do.

---

## Risks & Dependencies

- **Quota is 128 vCPUs.** One A100 box (plus one small box) at a time; a second A100 request gets the R5 quota message. 8×H100 needs the quota raised to 192.
- **On-demand GPU capacity in us-east-2 is the main risk, and it has materialized.** The probe (U2) found no on-demand P capacity in 174 attempts, 4×L40S launched once in 135 attempts, and 1×L40S launched 60% of the time (see the 2026-12-07 revision log). The move and capacity-block paths are the fallbacks; whether dev boxes can rely on on-demand 1×L40S is still open.
- **SSM tunnel idle behavior is unverified for long VS Code sessions.** Research found reports of port-forward sessions dropping. The runbook's first-session checklist includes a 2-hour soak with `ServerAliveInterval 30` and a 60-minute idle timeout in the Session Manager preferences. Those preferences are a Region-wide document that may already exist, so the runbook sets them by CLI and Terraform does not manage them.
- **Instance-role credentials are readable by anyone with a shell on the box** (hop limit 2 for docker). The role is deliberately tiny (KTD14). Scientists only reach their own box (U9).
- **Volume initialization cost.** Provisioned Rate for Volume Initialization is billed per GiB of snapshot data; the exact rate was not confirmed. A move of a 2 TB volume takes about 2 hours at 300 MiB/s to fully warm. The volume is usable immediately, but slower until then.
- **First application code in the repo.** Python, pytest, ruff, and a new archive provider are all new conventions here. U10 wires them into pre-commit so they cannot rot.
- **Runbook numbering collides with PR #4** if both land without coordination. U10 numbers after whatever is on `main` at implementation time.

---

## Sources & Research

- Pricing (2026-11-14 AWS price list): p5.48xlarge $55.04/hr, p5.4xlarge $6.88/hr, p5 Capacity Block $47.757/hr; quota L-417A185B defaults to 0.
- EC2 Instance Connect Endpoint quotas, including the 3,600 s maximum connection duration and 20 connections per endpoint: docs.aws.amazon.com/AWSEC2/latest/UserGuide/eice-quotas.html.
- Session Manager SSH and timeouts: docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-getting-started-enable-ssh-connections.html, session-preferences-timeout.html, session-preferences-max-timeout.html; port-forward idle drop report: github.com/aws/aws-sdk-go/issues/4691.
- EBS attach after launch, NVMe serial identification, initialization, and Fast Snapshot Restore limits: docs.aws.amazon.com/ebs/latest/userguide/identify-nvme-ebs-device.html, ebs-initialize.html, ebs-fast-snapshot-restore.html.
- DLM orphaning under count-based retention: docs.aws.amazon.com/ebs/latest/userguide/snapshot-lifecycle.html.
- DLAMI AL2023 instance store at `/opt/dlami/nvme` and p5.4xlarge support (release 20250808): docs.aws.amazon.com/dlami/latest/devguide/aws-deep-learning-x86-base-gpu-ami-amazon-linux-2023.html.
- CloudWatch alarm terminate actions cannot use metric math: docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/UsingAlarmActions.html.
- Capacity Block launches and 11:00 UTC termination: docs.aws.amazon.com/AWSEC2/latest/UserGuide/capacity-blocks-launch.html.
- Slack signature verification, 3 s ack, `response_url` limits: docs.slack.dev/authentication/verifying-requests-from-slack, docs.slack.dev/interactivity/handling-user-interaction.
- Lambda Function URL permission change (October 2025, two statements): docs.aws.amazon.com/lambda/latest/dg/urls-auth.html; async retry behavior: invocation-async-error-handling.html; runtimes: lambda-runtimes.html.
- House patterns: `stacks/fleet/templates/user_data.sh.tpl`, `stacks/runtime/fsx.tf`, `stacks/fleet/iam.tf`, `stacks/fleet/tests/fleet.tftest.hcl`, `scripts/generate-key.sh`, `docs/runbooks.md`.
