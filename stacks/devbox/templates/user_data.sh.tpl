#!/usr/bin/env bash
# Rendered once by templatefile() in stacks/devbox/launch_template.tf; the same
# script boots every dev box. It holds nothing per-scientist and no secrets:
# the owner comes from the instance's own tags (instance metadata), and their
# UID and public key from the scientist registry in SSM.
#
# Contract with the worker Lambda (docs/devbox.md, "How a session works"):
#   - the worker attaches the owner's home volume once the instance is running;
#     this script waits for it by volume ID, never by device order;
#   - success is a BootComplete=1 datapoint in CloudWatch, which the worker
#     turns into the "ready" message;
#   - failure is `shutdown -h now`; the launch template sets shutdown to
#     terminate, so a box that can't mount its owner's home never bills on.
set -Eeuo pipefail

REGION="${region}"
REGISTRY_PATH="${registry_path}"
NAMESPACE="${metric_namespace}"
CANNED_BUCKET="${canned_data_bucket}"
CANNED_PREFIX="${canned_data_prefix}"

# Overridable only so tests/test_boot_script.py can point these at fakes.
DISK_BY_ID="$${DEVBOX_DISK_BY_ID:-/dev/disk/by-id}"
DEVICE_WAIT_TRIES="$${DEVBOX_DEVICE_WAIT_TRIES:-120}" # x 5 s = 10 minutes
DEVICE_WAIT_SLEEP="$${DEVBOX_DEVICE_WAIT_SLEEP:-5}"
NVME_ROOT=/opt/dlami/nvme
STATE_DIR=/var/lib/devbox

log() { echo "devbox-boot: $*"; }

# Nothing here may stop the shutdown: a box that can't boot must not bill on.
fail() {
  trap - ERR
  set +e
  log "FATAL: $1"
  {
    mkdir -p /etc/motd.d &&
      printf 'devbox boot FAILED: %s\nThis box is shutting down and will terminate.\n' "$1" >/etc/motd.d/00-devbox-failed
  } 2>/dev/null
  shutdown -h now
  exit 1
}

imds() {
  local token
  token="$(curl -sSf -X PUT -H 'X-aws-ec2-metadata-token-ttl-seconds: 300' \
    http://169.254.169.254/latest/api/token)" || return 1
  curl -sSf -H "X-aws-ec2-metadata-token: $token" "http://169.254.169.254/latest/$1"
}

json_field() { python3 -c 'import json, sys; print(json.loads(sys.argv[1])[sys.argv[2]])' "$1" "$2"; }

# Waits for the attached EBS volume to appear and prints its device path.
# Nitro exposes it as an NVMe disk whose serial is the volume ID minus the dash.
wait_for_home_device() {
  local vol="$1" link
  link="$DISK_BY_ID/nvme-Amazon_Elastic_Block_Store_$${vol//-/}"
  for _ in $(seq 1 "$DEVICE_WAIT_TRIES"); do
    if [ -e "$link" ]; then
      readlink -f "$link"
      return 0
    fi
    sleep "$DEVICE_WAIT_SLEEP"
  done
  return 1
}

# Formats the device only if it carries no filesystem at all. A blkid error
# other than "nothing found" (exit 2) stops the boot rather than risk mkfs on
# a disk holding someone's home directory. Prints 1 if it formatted, else 0.
ensure_home_filesystem() {
  local dev="$1" rc=0
  blkid -p "$dev" >/dev/null 2>&1 || rc=$?
  case "$rc" in
  0) echo 0 ;;
  2)
    mkfs.xfs -q -L devbox-home "$dev" >&2
    echo 1
    ;;
  *) return 1 ;;
  esac
}

mount_home() {
  local dev="$1" home="$2" uuid
  if mountpoint -q "$home"; then
    return 0
  fi
  if [ ! -d "$home" ]; then
    mkdir -p "$home"
    # An empty, immutable mountpoint: if the mount ever goes missing, writes
    # fail loudly instead of landing on the root disk.
    chattr +i "$home"
  fi
  uuid="$(blkid -s UUID -o value "$dev")"
  if ! grep -q "^UUID=$uuid " /etc/fstab; then
    echo "UUID=$uuid $home xfs defaults,nofail 0 2" >>/etc/fstab
  fi
  mount "$home"
  # Grow online in case an admin enlarged the volume since last session.
  xfs_growfs "$home" >/dev/null
}

create_user() {
  local user="$1" uid="$2" home="$3"
  getent group "$user" >/dev/null || groupadd -g "$uid" "$user"
  id "$user" >/dev/null 2>&1 || useradd -u "$uid" -g "$uid" -M -d "$home" -s /bin/bash "$user"
  if getent group docker >/dev/null; then
    usermod -aG docker "$user"
  fi
  # It is the scientist's own box; instance-role credentials are reachable
  # from IMDS without root anyway, so sudo adds no AWS access.
  printf '%s ALL=(ALL) NOPASSWD:ALL\n' "$user" >"/etc/sudoers.d/90-devbox-$user"
  chmod 0440 "/etc/sudoers.d/90-devbox-$user"
}

install_ssh_key() {
  local user="$1" key="$2"
  # The registry key lives outside the home volume, so rotating it in
  # terraform.tfvars takes effect at the next session. Keys the scientist
  # adds to ~/.ssh/authorized_keys keep working too.
  install -d -m 0755 /etc/ssh/devbox_keys
  printf '%s\n' "$key" >"/etc/ssh/devbox_keys/$user"
  chmod 0644 "/etc/ssh/devbox_keys/$user"
  cat >/etc/ssh/sshd_config.d/10-devbox.conf <<'SSHD'
AuthorizedKeysFile .ssh/authorized_keys /etc/ssh/devbox_keys/%u
PasswordAuthentication no
SSHD
  # try-reload-or-restart: works whether or not sshd has started yet this boot.
  systemctl try-reload-or-restart sshd
}

# The Deep Learning AMI mounts instance-store NVMe at /opt/dlami/nvme itself.
# Wait briefly for it, and assemble it only if the AMI didn't.
ensure_nvme_scratch() {
  local disks=() d
  for _ in $(seq 1 24); do
    mountpoint -q "$NVME_ROOT" && return 0
    sleep 5
  done
  for d in "$DISK_BY_ID"/nvme-Amazon_EC2_NVMe_Instance_Storage_*; do
    [ -e "$d" ] || continue
    case "$d" in *-part*) continue ;; esac
    disks+=("$(readlink -f "$d")")
  done
  if [ "$${#disks[@]}" -gt 0 ]; then
    mapfile -t disks < <(printf '%s\n' "$${disks[@]}" | sort -u)
  fi
  mkdir -p "$NVME_ROOT"
  case "$${#disks[@]}" in
  0)
    log "no instance store found; scratch will live on the root disk"
    return 0
    ;;
  1) mkfs.xfs -q -f "$${disks[0]}" && mount "$${disks[0]}" "$NVME_ROOT" ;;
  *)
    command -v mdadm >/dev/null || dnf install -y -q mdadm
    mdadm --create /dev/md/devbox-nvme --run --level=0 --raid-devices="$${#disks[@]}" "$${disks[@]}"
    mkfs.xfs -q -f /dev/md/devbox-nvme
    mount /dev/md/devbox-nvme "$NVME_ROOT"
    ;;
  esac
}

setup_scratch() {
  local user="$1" home="$2" scratch
  scratch="$NVME_ROOT/scratch/$user"
  install -d -m 0755 "$NVME_ROOT/scratch"
  install -d -o "$user" -g "$user" -m 0750 "$scratch"
  printf '%s\n' \
    "Local NVMe scratch: fast, and ERASED when this box terminates" \
    "(/gpu down, idle shutdown, or the session time limit)." \
    "Keep anything you need in your home directory, which persists." \
    >"$scratch/README-ERASED-AT-TERMINATION"
  if [ ! -e "$home/scratch" ] && [ ! -L "$home/scratch" ]; then
    ln -s "$scratch" "$home/scratch"
    chown -h "$user:$user" "$home/scratch"
  fi
}

write_motd() {
  mkdir -p /etc/motd.d
  cat >/etc/motd.d/10-devbox <<'MOTD'
=====================================================================
 Multi-scale dev box
   ~/          your home volume: persists between sessions
   ~/scratch   local NVMe: ERASED when this box terminates
   /opt/dlami/nvme/canned   shared canned data (ready when .ready exists)
 Run long jobs in tmux: a laptop sleeping drops your shell, not the box.
 Idle boxes are nudged in Slack, then terminated. /gpu down when done.
=====================================================================
MOTD
}

start_canned_copy() {
  [ -n "$CANNED_BUCKET" ] || return 0
  install -d -m 0755 "$NVME_ROOT/canned"
  # In the background: the "ready" message does not wait for the data.
  systemd-run --unit=devbox-canned-data --description="Copy canned data to local NVMe" \
    /bin/bash -c "aws s3 sync 's3://$CANNED_BUCKET/$CANNED_PREFIX' '$NVME_ROOT/canned' --only-show-errors --region '$REGION' && touch '$NVME_ROOT/canned/.ready'"
}

install_metrics_timer() {
  cat >/usr/local/bin/devbox-metrics <<'METRICS'
${metrics_script}
METRICS
  chmod 0755 /usr/local/bin/devbox-metrics
  cat >/etc/systemd/system/devbox-metrics.service <<'UNIT'
[Unit]
Description=Publish dev-box activity metrics to CloudWatch

[Service]
Type=oneshot
ExecStart=/usr/local/bin/devbox-metrics
UNIT
  cat >/etc/systemd/system/devbox-metrics.timer <<'UNIT'
[Unit]
Description=Publish dev-box activity metrics every minute

[Timer]
OnBootSec=30s
OnUnitActiveSec=60s
AccuracySec=5s

[Install]
WantedBy=timers.target
UNIT
  systemctl daemon-reload
  systemctl enable --now devbox-metrics.timer
}

publish_boot_complete() {
  aws cloudwatch put-metric-data --region "$REGION" --namespace "$NAMESPACE" \
    --metric-name BootComplete --value 1 --unit Count \
    --dimensions "InstanceId=$1"
}

main() {
  exec > >(tee -a /var/log/devbox-boot.log) 2>&1
  trap 'fail "boot script error at line $LINENO"' ERR
  log "start $(date -u +%FT%TZ)"
  mkdir -p "$STATE_DIR"

  local instance_id owner home_volume entry uid pubkey home dev fresh
  instance_id="$(imds meta-data/instance-id)" || fail "cannot read instance metadata"
  owner="$(imds meta-data/tags/instance/Owner)" || fail "instance has no Owner tag"
  home_volume="$(imds meta-data/tags/instance/devbox:home-volume)" || fail "instance has no devbox:home-volume tag"
  [[ "$owner" =~ ^[a-z_][a-z0-9_-]{0,30}$ ]] || fail "Owner tag is not a valid username"
  [[ "$home_volume" =~ ^vol-[0-9a-f]+$ ]] || fail "devbox:home-volume tag is not a volume ID"

  entry="$(aws ssm get-parameter --region "$REGION" --name "$REGISTRY_PATH/$owner" \
    --query Parameter.Value --output text)" || fail "no registry entry for $owner"
  uid="$(json_field "$entry" uid)"
  pubkey="$(json_field "$entry" ssh_public_key)"
  home="/home/$owner"

  log "waiting for home volume $home_volume"
  dev="$(wait_for_home_device "$home_volume")" || fail "home volume $home_volume never appeared"
  fresh="$(ensure_home_filesystem "$dev")" || fail "cannot read the filesystem on $dev; refusing to format it"
  mount_home "$dev" "$home"
  create_user "$owner" "$uid" "$home"
  if [ "$fresh" = 1 ]; then
    cp -a /etc/skel/. "$home/"
    chown -R "$owner:$owner" "$home"
  fi
  # Also fixes a home whose top directory came out root-owned.
  chown "$owner:$owner" "$home"
  install_ssh_key "$owner" "$pubkey"

  ensure_nvme_scratch
  setup_scratch "$owner" "$home"
  write_motd
  start_canned_copy
  install_metrics_timer
  publish_boot_complete "$instance_id"
  date -u +%FT%TZ >"$STATE_DIR/boot-complete"
  log "complete $(date -u +%FT%TZ)"
}

if [ "$${DEVBOX_BOOT_SOURCE_ONLY:-0}" != 1 ]; then
  main
fi
