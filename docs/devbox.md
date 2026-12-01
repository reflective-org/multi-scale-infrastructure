# GPU dev boxes on demand

`stacks/devbox` gives each scientist a GPU machine they start and stop from Slack. `/gpu up` starts an 8×A100 box (or 8×H100, or 1×H100) in a few minutes with their own home directory attached. `/gpu down` ends it. The home directory persists between sessions; the machine does not. An idle box gets a Slack nudge and is then terminated, so a forgotten box costs at most about an hour and a half.

It replaces an always-on box only if boxes really are started on demand and stopped when not in use. Total use under about **528 A100-box hours** or **211 H100-box hours** a month costs less than one always-on Voltage Park 8×H100 box (about $11.6k a month).

- [How a session works](#how-a-session-works)
- [Cost](#cost)
- [Setting up (admins, once)](#setting-up-admins-once)
- [Capacity probe week](#capacity-probe-week)
- [Onboarding a scientist](#onboarding-a-scientist)
- [Using it (scientists)](#using-it-scientists)
- [Zone moves](#zone-moves)
- [Capacity blocks](#capacity-blocks)
- [Offboarding a scientist](#offboarding-a-scientist)
- [Break-glass: when Slack or the Lambdas are down](#break-glass-when-slack-or-the-lambdas-are-down)
- [Troubleshooting](#troubleshooting)
- [Tearing down](#tearing-down)
- [Tests](#tests)

## How a session works

```text
/gpu up ──► ingress Lambda ──► worker Lambda ──► EC2: launch in the home volume's zone
                (verifies Slack's        │            │
                 signature, acks)        │            ▼ running (EventBridge event)
                                         ├──────► attach the scientist's home volume
                                         │            │
                                         │            ▼ boot script mounts it at /home/<user>
                                         │            ▼ publishes BootComplete
                                         └──────► tick (every 2 min): "ready" DM, idle checks,
                                                  time limit, stuck sessions, cleanup
```

- **What persists:** each scientist's home volume (encrypted gp3, size set per scientist), holding their home directory, conda/pip environments, code, and dotfiles. It is snapshotted daily and kept for 14 days.
- **What doesn't:** the machine itself, and `~/scratch`, a link to the box's local NVMe disks. Scratch is fast and erased at termination.
- **Canned data:** if `canned_data_bucket` is set, each box copies it from S3 to `/opt/dlami/nvme/canned` in the background after boot. The file `.ready` appears in that folder when the copy is done.
- **Who owns what:** OpenTofu owns the durable pieces (network, IAM, launch template, Lambdas, the session table, the scientist registry, the snapshot policy). The worker Lambda creates and deletes instances and home volumes, so they never appear in OpenTofu state, and `tofu destroy` cannot delete scientist data.
- **Secrets:** none in this repository or in state. The Slack signing secret and bot token live only in one Secrets Manager secret whose value an admin sets by hand. GitHub access from a box uses SSH agent forwarding from the scientist's laptop.

### Sizes

| `/gpu up …` | Instance | GPUs | vCPUs (quota) | On-demand price (us-east-2) |
|---|---|---|---|---|
| *(default)* `a100` | p4d.24xlarge | 8×A100 40GB | 96 | $21.96/hour |
| `h100` | p5.48xlarge | 8×H100 80GB | 192 | $55.04/hour |
| `small` | p5.4xlarge | 1×H100 80GB | 16 | $6.88/hour |
| `l40s` | g6e.4xlarge | 1×L40S 48GB | 16 | $3.00/hour |
| `l40s4` | g6e.12xlarge | 4×L40S 48GB | 48 | $10.49/hour |

AWS limits each family of instance types by its own quota, measured in vCPUs:

- **P sizes** (`a100`, `h100`, `small`) count against **Running On-Demand P instances** (L-417A185B). This account's quota is 128 vCPUs in us-east-2, which allows one A100 box (96), or one A100 box plus one small box (112), but not an H100 box (192). That is why `a100` is the default. When AWS raises the quota to 192 or more, set `default_size = "h100"` if that's what the team wants.
- **G sizes** (`l40s`, `l40s4`) count against the separate **Running On-Demand G and VT instances** (L-DB2E81BA). It is 0 in us-east-2 until AWS raises it, so these sizes fail with a quota message until then. They're meant for everyday development and small runs: AWS usually has G capacity when P capacity is scarce, and they cost much less. They don't match the A100/H100 boxes for 80GB memory, NVLink between GPUs or H100-only features such as FP8. If P capacity stays scarce, set `default_size = "l40s"` and use [capacity blocks](#capacity-blocks) for A100/H100 work.

Sizes and prices are variables (`sizes`, `default_size`).

### Cost safety

- **Idle nudge, then termination.** A box is idle when, for 60 minutes straight, its busiest GPU stays under 5%, no CPU core is more than half busy, and network traffic stays under 5 Mbps. Its owner then gets a Slack DM with **Snooze** (2 hours, 3 per session) and **Terminate now** buttons. Logged-in terminals get the same warning on the box. Without a snooze, the box is terminated 30 minutes later.
- **Editing code without the GPUs counts as idle.** That's deliberate: an hour of no GPU, CPU or network activity is how a forgotten box looks. Snooze when you're reading or editing for a long stretch.
- **Time limit.** Every session ends after 48 hours, with warnings 60 and 15 minutes before. Start a new one to keep going.
- **Known limit:** each box's activity metrics are self-reported. A box's role can publish metrics in the dev-box namespace for any instance ID, so someone with `sudo` on one box could keep another box from looking idle. The 48-hour limit still applies.
- **No silent billing.** A box whose home volume never mounts shuts itself down (and the launch template makes shutdown terminate). A box that hasn't finished booting 25 minutes after launch is terminated. Any dev-box instance no session owns is terminated within about 10 minutes, and admins are told. If a box stops reporting activity, admins are told and the box is *not* terminated on that basis.

## Cost

| Item | When it bills | Rate |
|---|---|---|
| A100 box (p4d.24xlarge) | while running | $21.96/hour |
| H100 box (p5.48xlarge) | while running | $55.04/hour |
| Small box (p5.4xlarge) | while running | $6.88/hour |
| L40S box (g6e.4xlarge) | while running | $3.00/hour |
| 4×L40S box (g6e.12xlarge) | while running | $10.49/hour |
| Public IPv4 address | while running | $0.005/hour |
| Home volumes (gp3) | always | about $80/month per TB |
| Daily snapshots | always | $0.05 per GB-month of changed data |
| Secrets Manager secret | always | $0.40/month |
| Lambdas, DynamoDB, EventBridge, metrics | per use | a few dollars a month |

Break-even against one always-on Voltage Park 8×H100 box (about $11.6k a month): about 528 A100-box hours, or 211 H100-box hours, a month across all scientists.

## Setting up (admins, once)

You need: AWS CLI v2 with admin credentials for the account, OpenTofu 1.10+, and permission to create a Slack app in the workspace.

1. **Quotas.** Check both GPU quotas in us-east-2. The P quota must fit the P sizes you offer (96 vCPUs per A100 box, 192 per H100 box); the G quota must fit the G sizes (16 per `l40s` box, 48 per `l40s4` box):

   ```bash
   aws service-quotas get-service-quota --region us-east-2 --service-code ec2 --quota-code L-417A185B --query Quota.Value
   ```

   ```bash
   aws service-quotas get-service-quota --region us-east-2 --service-code ec2 --quota-code L-DB2E81BA --query Quota.Value
   ```

2. **Run the [capacity probe week](#capacity-probe-week)** before anyone depends on this. It can run before the stack exists.

3. **Create the Slack app** from [`stacks/devbox/slack-app-manifest.yaml`](../stacks/devbox/slack-app-manifest.yaml): <https://api.slack.com/apps> → Create New App → From a manifest. Install it to the workspace. Note the workspace ID (T…) and the app ID (A…, on Basic Information). Both are identifiers, not secrets.

4. **Configure the stack.**

   ```bash
   cd stacks/devbox
   cp backend.hcl.example backend.hcl            # state bucket and its region
   cp terraform.tfvars.example terraform.tfvars  # Slack IDs, scientists, options
   tofu init -backend-config=backend.hcl
   tofu plan -out tfplan
   tofu apply tfplan
   ```

5. **Store the Slack credentials.** From the Slack app's Basic Information page (Signing Secret) and OAuth & Permissions page (Bot User OAuth Token). The command reads both without echoing them:

   ```bash
   tofu output -raw put_slack_secret_command
   ```

   Run what it prints in your own terminal. Never put these values in a file in this repository.

6. **Point Slack at the stack.** Copy `tofu output -raw slack_request_url` into the Slack app's manifest in both places (`slash_commands[0].url` and `settings.interactivity.request_url`) and save.

7. **Pin the AMI.** Copy `tofu output -raw resolved_ami_id` into `ami_id` in `terraform.tfvars` and apply again. Otherwise any later apply (adding a scientist, for example) can move every box to a newer GPU driver without anyone deciding to.

8. **Session Manager idle timeout.** Session Manager closes idle sessions after 20 minutes by default. VS Code's keep-alives (`ServerAliveInterval 30` in the generated SSH config) normally prevent that, but a 60-minute timeout gives slack. This is a Region-wide setting that affects every Session Manager user in the account:

   ```bash
   aws ssm get-document --region us-east-2 --name SSM-SessionManagerRunShell --query Content --output text
   ```

   If the document exists, change `idleSessionTimeout` to `"60"` in its JSON and run `aws ssm update-document --region us-east-2 --name SSM-SessionManagerRunShell --document-version '$LATEST' --content file://prefs.json`. If it doesn't exist, open Systems Manager → Session Manager → Preferences in the console, set the idle timeout, and save.

9. **Budget alert.** In Billing → Budgets, create a monthly cost budget of about $11,600 for EC2 filtered to the tag `Project = multi-scale-devbox` (activate `Project` as a cost allocation tag first), with an alert at 80%. That alert is the signal that on-demand use has passed the cost of an always-on box.

10. **Onboard the first scientist** (next sections) and run the first-session checklist with them:
    - `/gpu up` → "ready" DM within about 10 minutes;
    - `ssh devbox` and VS Code Remote-SSH connect;
    - `nvidia-smi` shows the GPUs; `ls ~/scratch` works; canned data arrives;
    - leave VS Code connected for 2 hours (with a `tmux` job running) to confirm the tunnel holds;
    - `/gpu down` → "stopped" DM; `/gpu up` again → the same files are in the home directory.

## Capacity probe week

On-demand GPU capacity isn't guaranteed. [`scripts/capacity-probe.sh`](../scripts/capacity-probe.sh) measures, zone by zone, how often AWS will start a box and how long until it's connectable. Run it through a working week before retiring the always-on box.

- **What it tests by default:** the 8×A100 box (p4d.24xlarge), the 1×H100 box (p5.4xlarge), and the two L40S boxes (g6e.4xlarge, g6e.12xlarge). Each type is checked against its own quota (P or G and VT). A type that doesn't fit its quota is recorded as `quota-skip` without launching, so the L40S types cost nothing until the G quota is raised and are probed automatically after that. The 8×H100 box (p5.48xlarge) needs 192 vCPUs of P quota; add it with `--types a100x8,h100x1,h100x8` (or `--types all`, which also adds the 8×L40S g6e.48xlarge).
- **What each attempt does:** it starts one instance and records the result (`ok`, `ICE` for no capacity, `quota`, `unsupported`, or `other:<code>`). In `availability` mode it terminates the instance as soon as it's running. In `reachable` mode it first waits until Session Manager can reach it. It then waits for termination, so the next attempt isn't blocked by its own quota use. Every instance also powers itself off after 15 minutes and terminates on power-off, so a crashed script or a closed laptop can't leave one billing.
- **What it costs:** you pay only while an instance runs, by the second. Expect about $0.75 per successful A100 attempt, $0.25 per small attempt, $0.10 per L40S attempt and $0.35 per 4×L40S attempt in availability mode, and a few dollars per reachable-mode attempt. Failed attempts are free. A week on the schedule below is roughly $150–250.
- It refuses to run while dev-box sessions are up, because they share the quota. `--force` overrides this.

Before the stack exists, use the default VPC:

```bash
scripts/capacity-probe.sh --dry-run --subnets us-east-2a=subnet-example   # print the calls; changes nothing
scripts/capacity-probe.sh --default-vpc
```

Once the stack exists, use its subnets. Reachable mode needs the stack's instance profile:

```bash
scripts/capacity-probe.sh $(tofu -chdir=stacks/devbox output -raw probe_args)
scripts/capacity-probe.sh $(tofu -chdir=stacks/devbox output -raw probe_args) --mode reachable
```

**Schedule:** hourly, 9am–6pm Eastern, Monday to Friday, for a week. Use reachable mode at 9am and 2pm and availability mode otherwise. On a machine that stays awake (not a laptop that sleeps), with AWS credentials that last the week, crontab lines like these work (cron uses the machine's time zone):

```text
0 9,14 * * 1-5      cd /path/to/multi-scale-infrastructure && scripts/capacity-probe.sh $(tofu -chdir=stacks/devbox output -raw probe_args) --mode reachable >> probe.log 2>&1
0 10-13,15-18 * * 1-5 cd /path/to/multi-scale-infrastructure && scripts/capacity-probe.sh $(tofu -chdir=stacks/devbox output -raw probe_args) >> probe.log 2>&1
```

Or run it in `tmux` on any always-on host: `--rounds 45 --every 60`.

**Read the results:**

```bash
scripts/capacity-probe.sh --summary capacity-probe.csv
```

It prints success rate and median times per type and zone, failures by hour, and a verdict per type against this rule:

> **Go/no-go.** Retire the always-on box only when (1) the P quota fits the size the team needs, and (2) a working-hours probe week shows at least one zone where at least 80% of launches succeed and at least 80% of reachable-mode attempts are connectable within 15 minutes. Otherwise keep the always-on box, or use [capacity blocks](#capacity-blocks) for development weeks.

If one zone is clearly best, set every scientist's `preferred_az_suffix` to it, and zone moves will rarely be needed.

## Onboarding a scientist

1. **Add them to `scientists`** in `terraform.tfvars` and apply:
   - `uid`: unique and fixed forever (it owns their files);
   - `slack_user_id`: their Slack member ID (profile → ⋯ → Copy member ID);
   - `home_volume_gib`: 500–2000 is typical, and can be raised later (see below);
   - `preferred_az_suffix`: the best zone from the probe;
   - `ssh_public_key`: the public key VS Code will use.
2. **Give their AWS identity the connect policy** (`tofu output -raw scientist_policy_arn`) and the principal tag `devbox-user = <username>`. The tag is the access rule: they can open a tunnel only to a box whose `Owner` tag matches it.
   - **IAM user:**

     ```bash
     aws iam attach-user-policy --user-name alice --policy-arn "$(tofu -chdir=stacks/devbox output -raw scientist_policy_arn)"
     aws iam tag-user --user-name alice --tags Key=devbox-user,Value=alice
     ```

   - **IAM Identity Center:** add the customer managed policy `multi-scale-devbox-scientist` to their permission set. Under Settings → Attributes for access control, map the key `devbox-user` to the attribute holding their dev-box username (for example `${path:userName}` if their Identity Center username is the same).
3. **Laptop setup (the scientist):**
   - AWS CLI v2, and the Session Manager plugin for the AWS CLI;
   - AWS credentials for the account (`aws configure sso` then `aws sso login`, or an access key for an IAM user);
   - VS Code with the **Remote - SSH** extension;
   - the SSH config block, appended to `~/.ssh/config`:

     ```bash
     scripts/devbox-ssh-config.sh alice --region us-east-2 >> ~/.ssh/config
     ```

     Add `--profile <name>` if their AWS credentials use a named profile.
4. **First session.** `/gpu up` creates their home volume in their preferred zone and formats it. To bring data over from Voltage Park, run `rsync -a` from the old box to the new one over the SSH alias, or through S3.

**Growing a home volume:** stop the session, then `aws ec2 modify-volume --volume-id <id> --size <GiB>` (`/gpu status` shows the volume ID). The next session grows the filesystem automatically. Also raise `home_volume_gib` in `terraform.tfvars` so a re-created volume would match.

## Using it (scientists)

| In Slack | What happens |
|---|---|
| `/gpu up` | Starts an 8×A100 box. You'll get a DM when it's ready, usually in 5–10 minutes. |
| `/gpu up h100` / `/gpu up small` | An 8×H100 box (when the quota allows) or a 1×H100 box. |
| `/gpu up l40s` / `/gpu up l40s4` | A 1×L40S or 4×L40S box: cheaper, and easier to get, for everyday work (once the G quota is raised). |
| `/gpu status` | Your box's state, size, uptime and cost so far. |
| `/gpu down` | Stops your box. Your home directory is kept; `~/scratch` is erased. |
| `/gpu help` | The list of commands. |

**Connecting:** `ssh devbox`, or in VS Code: Remote-SSH: Connect to Host… → `devbox`. The SSH config finds your running box by its tags, so it works every session.

- **Run long jobs in `tmux`.** A laptop going to sleep drops your shell and VS Code's connection, but not the box or anything running in `tmux`.
- **GitHub:** `ForwardAgent yes` lets `git` on the box use the key in your laptop's SSH agent. Any key in your agent is usable from the box while you're connected, so prefer an agent that holds only your GitHub key. A key kept in `~/.ssh` on your home volume also works.
- **Where to put things:** code, environments and results go in your home directory. Large temporary files go in `~/scratch` (fast local NVMe, erased when the box stops). Canned data is in `/opt/dlami/nvme/canned`.
- **Idle nudges:** an hour with no GPU, CPU or network activity gets a DM with Snooze and Terminate-now buttons, and a warning in your terminals. If you're reading or editing for a while, click Snooze.
- **Sudo:** you have passwordless `sudo` on your own box.

## Zone moves

A home volume lives in one availability zone, so a box can only start in that zone. When AWS has no capacity there, `/gpu up` DMs an offer to move: one button per zone that offers the size, plus Cancel. The offer expires after 15 minutes.

On **Move**, the worker snapshots the home volume, restores it in the new zone with a provisioned initialization rate (300 MiB/s), and launches there. A 1 TB volume takes roughly 10–30 minutes before the box starts. Until then:

- Your old volume stays your home until the new box is fully booted. If the new zone has no capacity either, or the box fails to boot, nothing changes.
- Once the new box is ready, the restored volume becomes your home, and the old one is kept for 14 days (`superseded_volume_retention_days`). The move's snapshot is kept for the same 14 days.
- A move that hasn't finished within 2 hours is abandoned, and you and the admins are told.

Moves cost the snapshot storage and the initialization rate (billed per GiB restored).

## Capacity blocks

A capacity block is GPU capacity bought in advance for fixed dates ([`stacks/purchase`](../stacks/purchase)). It doesn't count against the on-demand quota, and it's cheaper per hour for 8×H100 ($47.76 versus $55.04). Dev boxes can use a block an admin has bought; the service never buys one.

1. Buy the block with `stacks/purchase`, preferably in the zone where most home volumes live.
2. Open it to dev boxes by tagging it. This is what stops a typed reservation ID from taking capacity bought for a training run:

   ```bash
   aws ec2 create-tags --region us-east-2 --resources cr-0123456789abcdef0 --tags Key=devbox:allowed,Value=true
   ```

3. Scientists run `/gpu up block cr-0123456789abcdef0` once the block is active. If the block is in a different zone from their home volume, they're offered a move to it.
4. AWS terminates block instances 30 minutes before the block ends. Scientists get warnings 60 and 15 minutes before that. The service refuses to start a box in a block with less than an hour left.

## Offboarding a scientist

1. `/gpu down @them` (admin), or wait for their session to end.
2. Take a final snapshot outside the daily schedule, so retention never deletes it:

   ```bash
   aws ec2 create-snapshot --region us-east-2 --volume-id <their home volume> --description "devbox final: alice" \
     --tag-specifications 'ResourceType=snapshot,Tags=[{Key=Name,Value=devbox-final-alice}]'
   ```

3. Remove them from `scientists` and apply. Slack stops accepting their commands within 5 minutes.
4. Detach the connect policy and remove the `devbox-user` tag (or their permission set).
5. When you're sure, delete the volume (`aws ec2 delete-volume`) and their session row:

   ```bash
   aws dynamodb delete-item --region us-east-2 --table-name multi-scale-devbox-sessions --key '{"username":{"S":"alice"}}'
   ```

## Break-glass: when Slack or the Lambdas are down

- **List every dev box:**

  ```bash
  aws ec2 describe-instances --region us-east-2 --filters Name=tag:Stack,Values=devbox Name=instance-state-name,Values=pending,running \
    --query 'Reservations[].Instances[].[InstanceId,Tags[?Key==`Owner`]|[0].Value,InstanceType,LaunchTime]' --output table
  ```

- **Stop someone's box:** `aws ec2 terminate-instances --region us-east-2 --instance-ids <id>`. Home volumes are never deleted with the box.
- **Run a command without Slack:** invoke the worker directly. Replies that would go to Slack are dropped, so check the result with `/gpu status` or the session table:

  ```bash
  aws lambda invoke --region us-east-2 --function-name multi-scale-devbox-worker --invocation-type Event \
    --cli-binary-format raw-in-base64-out \
    --payload '{"kind":"command","user":"alice","command":{"name":"up","size":"a100"}}' /dev/null
  aws dynamodb get-item --region us-east-2 --table-name multi-scale-devbox-sessions --key '{"username":{"S":"alice"}}'
  ```

- **A session is stuck** in a state that the automatic timeouts don't clear: terminate its instance (if any), then delete the row as in [Offboarding](#offboarding-a-scientist) step 5. The next `/gpu up` finds the scientist's home volume again by its tags (`Owner`, `devbox:home = true`).
- **Logs:** CloudWatch log groups `/aws/lambda/multi-scale-devbox-ingress` and `/aws/lambda/multi-scale-devbox-worker`. The boot script logs to `/var/log/devbox-boot.log` on the box and to the console output.

## Troubleshooting

- **"Your box failed to boot."** The boot script couldn't mount the home volume or finish setup, so the box shut itself down. Look at the console output (the admins' alert includes the command) and search for `FATAL`. Common causes: the scientist was removed from the registry while a launch was in flight, or the volume was still detaching from the previous box.
- **"You have more than one home volume."** Two volumes carry `Owner = <user>` and `devbox:home = true`. Decide which is current, set `devbox:home = superseded` on the other, and try again.
- **"The account's On-Demand P (or G and VT) quota is in use" / "too small."** Each vCPU quota covers every instance of that family in the region, including ones outside dev boxes. Stop a box, use a size from the other family (the message suggests one), or request a quota increase.
- **`ssh devbox` says "No running dev box."** Start one with `/gpu up` and wait for the ready DM. If it is running, check that your AWS credentials are current (`aws sso login`) and carry the `devbox-user` tag.
- **The SSH connection drops after a while.** Check the Session Manager idle timeout (setup step 8) and that `ServerAliveInterval` is in your SSH config. Work in `tmux` so a drop doesn't kill jobs.

## Tearing down

1. Stop every session (`/gpu status all`, then `/gpu down @…`, or break-glass).
2. Turn off the session table's deletion protection: `aws dynamodb update-table --region us-east-2 --table-name multi-scale-devbox-sessions --no-deletion-protection-enabled`.
3. `tofu destroy`.
4. What remains, deliberately: every home volume, the daily snapshots (they expire on their own schedule), and any move snapshots and final snapshots. List them with the tag filter `Stack = devbox` and delete them by hand when you're sure.
5. The Slack secret is scheduled for deletion with a 30-day recovery window. To apply the stack again within those 30 days, restore and import it first:

   ```bash
   aws secretsmanager restore-secret --region us-east-2 --secret-id multi-scale-devbox/slack
   tofu import aws_secretsmanager_secret.slack "$(aws secretsmanager describe-secret --region us-east-2 --secret-id multi-scale-devbox/slack --query ARN --output text)"
   ```

## Tests

Nothing here touches AWS or Slack.

```bash
cd stacks/devbox && tofu test                       # plan-only, mocked AWS provider
python3 -m venv stacks/devbox/lambda/.venv
stacks/devbox/lambda/.venv/bin/pip install -r stacks/devbox/lambda/requirements-dev.txt
stacks/devbox/lambda/.venv/bin/python -m pytest stacks/devbox   # Lambda code, boot script, scripts
ruff check --config stacks/devbox/lambda/ruff.toml stacks/devbox/lambda
```

- **Plan tests** (`stacks/devbox/tests/devbox.tftest.hcl`): input validation, least-privilege IAM, no secrets in user data or Lambda environment, and the Lambda wiring.
- **Lambda tests** (`stacks/devbox/lambda/tests`, moto DynamoDB with in-memory fakes for EC2 and Slack): signature checks, every state transition, zone moves, idle nudges and snoozes, races, the reaper.
- **Boot-script tests** (`stacks/devbox/tests/test_boot_script.py`): the rendered scripts pass `bash -n` and shellcheck. The home-volume logic is checked against fake disks: it never reformats an existing filesystem and shuts down when the volume never appears.
- **Script tests** (`stacks/devbox/tests/test_scripts.py`): the capacity probe run end to end against a fake `aws` CLI, and the SSH config helper.
