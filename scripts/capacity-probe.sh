#!/usr/bin/env bash
#
# capacity-probe.sh — measure whether AWS will start an on-demand GPU box right
# now, zone by zone, and how long it takes to come up. Run it on a schedule for
# a week before scientists depend on the dev boxes (docs/devbox.md, "Capacity
# probe week").
#
# Every attempt starts one instance and terminates it as soon as it has its
# answer. Each instance also carries a dead-man switch: it powers itself off
# after 15 minutes and is set to terminate on power-off, so a crashed script or
# a closed laptop can't leave a GPU box billing.
#
# Usage:
#   scripts/capacity-probe.sh [options]
#   scripts/capacity-probe.sh --summary capacity-probe.csv
#
# Instance types (--types, comma-separated; aliases or raw types):
#   alias   type           GPUs           vCPUs  quota
#   a100x8  p4d.24xlarge   8×A100 40GB    96     P          (default)
#   h100x1  p5.4xlarge     1×H100 80GB    16     P          (default)
#   h100x8  p5.48xlarge    8×H100 80GB   192     P          needs a P quota of 192+
#   l40sx1  g6e.4xlarge    1×L40S 48GB    16     G and VT   (default)
#   l40sx4  g6e.12xlarge   4×L40S 48GB    48     G and VT   (default)
#   l40sx8  g6e.48xlarge   8×L40S 48GB   192     G and VT   needs a G quota of 192+
# To include the 8-GPU boxes the default quotas can't hold:
#   --types a100x8,h100x1,h100x8        (or: --types all, or PROBE_TYPES=... in the env)
# P types count against the On-Demand P quota (L-417A185B); G types against the
# separate On-Demand G and VT quota (L-DB2E81BA). A type whose vCPUs exceed its
# quota is recorded as quota-skip without launching anything, so the G types
# cost nothing until AWS raises that quota.
#
# Network (one of):
#   --subnets us-east-2a=subnet-...,us-east-2b=subnet-...
#       The dev-box stack's subnets. `tofu -chdir=stacks/devbox output -raw probe_args`
#       prints this together with --region, --security-group and --instance-profile.
#   --default-vpc
#       The account's default-VPC subnets, so the probe can run before the stack exists.
#
# Options:
#   --region REGION            default us-east-2
#   --azs us-east-2a,...       only these zones (default: every zone with a subnet)
#   --security-group sg-...    default: the VPC's default security group
#   --instance-profile NAME    required for --mode reachable (needs SSM permissions)
#   --mode availability        stop at "running": cheap; answers "could I get a box?" (default)
#   --mode reachable           wait for Session Manager to answer: answers "how long until I can connect?"
#   --csv PATH                 results file, appended to (default capacity-probe.csv)
#   --rounds N --every MIN     repeat N rounds, MIN minutes apart (default one round)
#   --force                    run even while dev-box sessions are up (they share the quota)
#   --dry-run                  print the AWS calls instead of making them
#   --summary PATH             summarize a results file and exit
#
# Cost: you pay per second (one-minute minimum) while each probe instance runs:
# about $0.75 per successful p4d.24xlarge attempt in availability mode, $0.25
# for p5.4xlarge, $0.10 for g6e.4xlarge, $0.35 for g6e.12xlarge, a few dollars
# per reachable-mode attempt. Failed launches are free.
#
# Requires: AWS CLI v2 with credentials for the account, and permission to
# run/terminate instances, read quotas and (reachable mode) SSM instance info.

set -euo pipefail

readonly AMI="resolve:ssm:/aws/service/deeplearning/ami/x86_64/base-oss-nvidia-driver-gpu-amazon-linux-2023/latest/ami-id"
readonly QUOTA_CODE_P="L-417A185B" # Running On-Demand P instances (vCPUs)
readonly QUOTA_CODE_G="L-DB2E81BA" # Running On-Demand G and VT instances (vCPUs)
readonly DEADMAN_MINUTES=15
readonly RUNNING_TIMEOUT_S="${PROBE_RUNNING_TIMEOUT_S:-600}"
readonly REACHABLE_TIMEOUT_S="${PROBE_REACHABLE_TIMEOUT_S:-900}"
readonly POLL_S="${PROBE_POLL_S:-5}"
readonly CSV_HEADER="timestamp_utc,region,az,instance_type,mode,result,seconds_to_running,seconds_to_reachable,instance_id,detail"

REGION="us-east-2"
TYPES="${PROBE_TYPES:-a100x8,h100x1,l40sx1,l40sx4}"
AZS=""
SUBNETS=""
DEFAULT_VPC=false
SECURITY_GROUP=""
INSTANCE_PROFILE=""
MODE="availability"
CSV="capacity-probe.csv"
ROUNDS=1
EVERY_MIN=60
FORCE=false
DRY_RUN=false
SUMMARY=""

# Written for bash 3.2 (macOS's /bin/bash): no associative arrays or mapfile,
# and empty arrays expanded with ${a[@]+"${a[@]}"} under set -u.
LAUNCHED=()     # instance IDs this run started and has not seen terminated
SUBNET_PAIRS=() # "az=subnet-id"
AZ_LIST=()
TYPE_LIST=()

die() {
  echo "capacity-probe: $1" >&2
  [ -n "${2:-}" ] && echo "  -> $2" >&2
  exit 1
}

log() { echo "[$(date -u +%H:%M:%S)] $*" >&2; }

usage() {
  sed -n '2,/^$/p' "$0" | sed 's/^# \{0,1\}//'
  exit "${1:-0}"
}

resolve_type() {
  case "$1" in
  a100x8) echo p4d.24xlarge ;;
  h100x1) echo p5.4xlarge ;;
  h100x8) echo p5.48xlarge ;;
  l40sx1) echo g6e.4xlarge ;;
  l40sx4) echo g6e.12xlarge ;;
  l40sx8) echo g6e.48xlarge ;;
  *.*) echo "$1" ;;
  *) die "unknown instance type or alias: $1" "use a100x8, h100x1, h100x8, l40sx1, l40sx4, l40sx8, all, or a raw type like g6e.4xlarge" ;;
  esac
}

aws_() {
  if $DRY_RUN; then
    printf '+ aws' >&2
    printf ' %q' "$@" >&2
    printf '\n' >&2
    return 0
  fi
  aws --region "$REGION" "$@"
}

# --- arguments -------------------------------------------------------------------

parse_args() {
  while [ $# -gt 0 ]; do
    case "$1" in
    --region) REGION="${2:?--region needs a value}"; shift 2 ;;
    --types) TYPES="${2:?--types needs a value}"; shift 2 ;;
    --azs) AZS="${2:?--azs needs a value}"; shift 2 ;;
    --subnets) SUBNETS="${2:?--subnets needs a value}"; shift 2 ;;
    --default-vpc) DEFAULT_VPC=true; shift ;;
    --security-group) SECURITY_GROUP="${2:?--security-group needs a value}"; shift 2 ;;
    --instance-profile) INSTANCE_PROFILE="${2:?--instance-profile needs a value}"; shift 2 ;;
    --mode) MODE="${2:?--mode needs a value}"; shift 2 ;;
    --csv) CSV="${2:?--csv needs a value}"; shift 2 ;;
    --rounds) ROUNDS="${2:?--rounds needs a value}"; shift 2 ;;
    --every) EVERY_MIN="${2:?--every needs a value}"; shift 2 ;;
    --force) FORCE=true; shift ;;
    --dry-run) DRY_RUN=true; shift ;;
    --summary) SUMMARY="${2:?--summary needs a value}"; shift 2 ;;
    -h | --help) usage 0 ;;
    *) die "unknown option: $1" "run with --help for usage" ;;
    esac
  done

  [ -n "$SUMMARY" ] && return 0

  case "$MODE" in
  availability | reachable) ;;
  *) die "unknown --mode: $MODE" "use availability or reachable" ;;
  esac
  if [ "$MODE" = reachable ] && [ -z "$INSTANCE_PROFILE" ]; then
    die "--mode reachable needs --instance-profile" "use the dev-box stack's instance_profile_name output (it has the SSM permissions)"
  fi
  [[ "$ROUNDS" =~ ^[1-9][0-9]*$ ]] || die "--rounds must be a positive whole number"
  [[ "$EVERY_MIN" =~ ^[1-9][0-9]*$ ]] || die "--every must be a positive whole number of minutes"
  if [ -n "$SUBNETS" ] && $DEFAULT_VPC; then
    die "--subnets and --default-vpc are alternatives" "pick one"
  fi
  if [ -z "$SUBNETS" ] && ! $DEFAULT_VPC; then
    die "no network given" "pass --subnets (tofu -chdir=stacks/devbox output -raw probe_args) or --default-vpc"
  fi
  if $DEFAULT_VPC && $DRY_RUN; then
    die "--dry-run needs --subnets" "--default-vpc looks subnets up in AWS"
  fi

  if [ "$TYPES" = all ]; then TYPES="a100x8,h100x1,h100x8,l40sx1,l40sx4,l40sx8"; fi
  local t types=()
  IFS=',' read -r -a types <<<"$TYPES"
  for t in ${types[@]+"${types[@]}"}; do TYPE_LIST+=("$(resolve_type "$t")"); done
  [ "${#TYPE_LIST[@]}" -gt 0 ] || die "--types is empty"
}

# --- network ---------------------------------------------------------------------

subnet_for() {
  local p
  for p in ${SUBNET_PAIRS[@]+"${SUBNET_PAIRS[@]}"}; do
    if [ "${p%%=*}" = "$1" ]; then
      echo "${p#*=}"
      return 0
    fi
  done
  return 1
}

load_subnets() {
  local pair az subnet pairs=()
  if $DEFAULT_VPC; then
    while read -r az subnet; do
      [ -n "$az" ] && SUBNET_PAIRS+=("$az=$subnet")
    done < <(aws --region "$REGION" ec2 describe-subnets \
      --filters Name=default-for-az,Values=true \
      --query 'Subnets[].[AvailabilityZone,SubnetId]' --output text)
    [ "${#SUBNET_PAIRS[@]}" -gt 0 ] || die "no default-VPC subnets in $REGION" "pass --subnets from the dev-box stack instead"
  else
    IFS=',' read -r -a pairs <<<"$SUBNETS"
    for pair in ${pairs[@]+"${pairs[@]}"}; do
      [[ "$pair" =~ ^[a-z0-9-]+[a-z]=subnet-[0-9a-f]+$ ]] || die "bad --subnets entry: $pair" "use az=subnet-id, e.g. us-east-2a=subnet-0123abcd"
      SUBNET_PAIRS+=("$pair")
    done
  fi

  if [ -n "$AZS" ]; then
    IFS=',' read -r -a AZ_LIST <<<"$AZS"
    for az in ${AZ_LIST[@]+"${AZ_LIST[@]}"}; do
      subnet_for "$az" >/dev/null || die "no subnet for $az" "add $az=subnet-... to --subnets, or drop it from --azs"
    done
  else
    while IFS= read -r az; do AZ_LIST+=("$az"); done < <(printf '%s\n' "${SUBNET_PAIRS[@]%%=*}" | sort)
  fi
}

# --- preflight -------------------------------------------------------------------

refuse_if_sessions_running() {
  $DRY_RUN && return 0
  local ids
  ids="$(aws --region "$REGION" ec2 describe-instances \
    --filters Name=tag:Stack,Values=devbox Name=instance-state-name,Values=pending,running,stopping \
    --query 'Reservations[].Instances[].InstanceId' --output text)"
  if [ -n "$ids" ] && [ "$ids" != None ]; then
    if $FORCE; then
      log "warning: dev-box sessions are running ($ids); probing anyway (--force)"
    else
      die "dev-box sessions are running ($ids); they share the GPU quota" "wait until they stop, or pass --force"
    fi
  fi
}

# Each instance family group has its own On-Demand vCPU quota. bash 3.2 has no
# associative arrays, so the two the probe knows about get a variable each.
QUOTA_P=""
QUOTA_G=""

quota_group() {
  case "$1" in
  p*) echo P ;;
  g* | vt*) echo G ;;
  *) echo "" ;;
  esac
}

quota_code() { case "$1" in P) echo "$QUOTA_CODE_P" ;; G) echo "$QUOTA_CODE_G" ;; esac; }
quota_label() { case "$1" in P) echo P ;; G) echo "G and VT" ;; esac; }
quota_for() { case "$1" in P) echo "$QUOTA_P" ;; G) echo "$QUOTA_G" ;; esac; }

# Prints the group's quota as a whole number of vCPUs, or nothing if unreadable.
read_quota() {
  local group="$1" code value
  code="$(quota_code "$group")"
  value="$(aws --region "$REGION" service-quotas get-service-quota --service-code ec2 \
    --quota-code "$code" --query 'Quota.Value' --output text 2>/dev/null || true)"
  if [[ "$value" =~ ^[0-9]+(\.[0-9]+)?$ ]]; then
    log "On-Demand $(quota_label "$group") quota ($code) in $REGION: ${value%.*} vCPUs"
    echo "${value%.*}"
  else
    log "warning: couldn't read the $(quota_label "$group") quota ($code); launches will report quota errors themselves"
  fi
}

load_quota() {
  $DRY_RUN && return 0
  local t need_p=false need_g=false
  for t in "${TYPE_LIST[@]}"; do
    case "$(quota_group "$t")" in P) need_p=true ;; G) need_g=true ;; esac
  done
  if $need_p; then QUOTA_P="$(read_quota P)"; fi
  if $need_g; then QUOTA_G="$(read_quota G)"; fi
}

vcpus_of() {
  aws --region "$REGION" ec2 describe-instance-types --instance-types "$1" \
    --query 'InstanceTypes[0].VCpuInfo.DefaultVCpus' --output text
}

offered_azs() {
  aws --region "$REGION" ec2 describe-instance-type-offerings --location-type availability-zone \
    --filters "Name=instance-type,Values=$1" --query 'InstanceTypeOfferings[].Location' --output text
}

# --- one attempt -----------------------------------------------------------------

csv_row() {
  # timestamp,region,az,type,mode,result,s_running,s_reachable,instance,detail
  local IFS=,
  echo "$*" >>"$CSV"
}

error_code() { sed -n 's/.*An error occurred (\([A-Za-z0-9.]*\)).*/\1/p' <<<"$1" | head -n 1; }

classify() {
  case "$1" in
  *InsufficientInstanceCapacity* | *InsufficientCapacity*) echo ICE ;;
  VcpuLimitExceeded | InstanceLimitExceeded) echo quota ;;
  Unsupported) echo unsupported ;;
  *) echo "other:${1:-unknown}" ;;
  esac
}

instance_state() {
  aws --region "$REGION" ec2 describe-instances --instance-ids "$1" \
    --query 'Reservations[0].Instances[0].[State.Name,StateReason.Code]' --output text
}

terminate() {
  local id="$1"
  aws_ ec2 terminate-instances --instance-ids "$id" >/dev/null || true
  if ! $DRY_RUN; then
    # Wait, so the next attempt isn't refused by our own instance's quota.
    aws --region "$REGION" ec2 wait instance-terminated --instance-ids "$id" 2>/dev/null ||
      log "warning: $id not terminated yet; its dead-man switch will finish the job"
  fi
  local keep=() x
  for x in ${LAUNCHED[@]+"${LAUNCHED[@]}"}; do [ "$x" = "$id" ] || keep+=("$x"); done
  LAUNCHED=(${keep[@]+"${keep[@]}"})
}

cleanup() {
  local id
  for id in ${LAUNCHED[@]+"${LAUNCHED[@]}"}; do
    log "cleanup: terminating $id"
    aws --region "$REGION" ec2 terminate-instances --instance-ids "$id" >/dev/null 2>&1 || true
  done
}

attempt() {
  local az="$1" itype="$2" ts subnet out rc code id start t_run="" t_reach="" result detail="" state reason
  ts="$(date -u +%FT%TZ)"
  subnet="$(subnet_for "$az")"

  local args=(
    ec2 run-instances
    --image-id "$AMI"
    --instance-type "$itype"
    --subnet-id "$subnet"
    --count 1
    --instance-initiated-shutdown-behavior terminate
    --user-data "#!/bin/bash
shutdown -h +$DEADMAN_MINUTES"
    --metadata-options HttpTokens=required
    --block-device-mappings 'DeviceName=/dev/xvda,Ebs={Encrypted=true,DeleteOnTermination=true,VolumeType=gp3}'
    --tag-specifications "ResourceType=instance,Tags=[{Key=Stack,Value=devbox-probe},{Key=Name,Value=devbox-probe},{Key=Project,Value=multi-scale-devbox},{Key=ManagedBy,Value=capacity-probe}]"
    --query 'Instances[0].InstanceId' --output text
  )
  [ -n "$SECURITY_GROUP" ] && args+=(--security-group-ids "$SECURITY_GROUP")
  [ -n "$INSTANCE_PROFILE" ] && args+=(--iam-instance-profile "Name=$INSTANCE_PROFILE")

  if $DRY_RUN; then
    aws_ "${args[@]}"
    return 0
  fi

  start="$(date +%s)"
  rc=0
  out="$(aws_ "${args[@]}" 2>&1)" || rc=$?
  if [ "$rc" -ne 0 ]; then
    code="$(error_code "$out")"
    result="$(classify "$code")"
    log "$az $itype: $result"
    csv_row "$ts" "$REGION" "$az" "$itype" "$MODE" "$result" "" "" "" "${code:-error}"
    return 0
  fi
  id="$out"
  LAUNCHED+=("$id")
  log "$az $itype: launched $id"

  result=""
  while [ -z "$result" ]; do
    read -r state reason < <(instance_state "$id")
    case "$state" in
    running) t_run=$(($(date +%s) - start)); result=ok ;;
    shutting-down | terminated)
      result="$(classify "$reason")"
      [ "$result" = ICE ] || result="other:$reason"
      detail="$reason"
      ;;
    *)
      if [ $(($(date +%s) - start)) -ge "$RUNNING_TIMEOUT_S" ]; then
        result="other:running-timeout"
      else
        sleep "$POLL_S"
      fi
      ;;
    esac
  done

  if [ "$result" = ok ] && [ "$MODE" = reachable ]; then
    while :; do
      if [ "$(aws --region "$REGION" ssm describe-instance-information \
        --filters "Key=InstanceIds,Values=$id" \
        --query 'InstanceInformationList[0].PingStatus' --output text 2>/dev/null)" = Online ]; then
        t_reach=$(($(date +%s) - start))
        break
      fi
      if [ $(($(date +%s) - start)) -ge "$REACHABLE_TIMEOUT_S" ]; then
        result=unreachable
        break
      fi
      sleep "$POLL_S"
    done
  fi

  log "$az $itype: $result${t_run:+ (running in ${t_run}s)}${t_reach:+, reachable in ${t_reach}s}"
  csv_row "$ts" "$REGION" "$az" "$itype" "$MODE" "$result" "$t_run" "$t_reach" "$id" "$detail"
  terminate "$id"
}

run_round() {
  local itype az vcpus offered group quota
  for itype in "${TYPE_LIST[@]}"; do
    offered=""
    if ! $DRY_RUN; then
      vcpus="$(vcpus_of "$itype")"
      group="$(quota_group "$itype")"
      quota="$(quota_for "$group")"
      if [ -n "$quota" ] && [[ "$vcpus" =~ ^[0-9]+$ ]] && [ "$vcpus" -gt "$quota" ]; then
        log "$itype needs $vcpus vCPUs but the On-Demand $(quota_label "$group") quota is $quota: recording quota-skip (raise $(quota_code "$group") to probe it)"
        for az in "${AZ_LIST[@]}"; do
          csv_row "$(date -u +%FT%TZ)" "$REGION" "$az" "$itype" "$MODE" quota-skip "" "" "" "needs $vcpus vCPUs; $(quota_label "$group") quota $quota"
        done
        continue
      fi
      offered=" $(offered_azs "$itype" | tr '\t' ' ') "
    fi
    for az in "${AZ_LIST[@]}"; do
      if ! $DRY_RUN && [[ "$offered" != *" $az "* ]]; then
        csv_row "$(date -u +%FT%TZ)" "$REGION" "$az" "$itype" "$MODE" unsupported "" "" "" "not offered in $az"
        continue
      fi
      attempt "$az" "$itype"
    done
  done
}

# --- summary ---------------------------------------------------------------------

summarize() {
  local file="$1"
  [ -f "$file" ] || die "no such file: $file"
  awk -F, '
    function median(list,   n, a, i, j, t) {
      n = split(list, a, " ")
      if (n == 0) return "-"
      for (i = 2; i <= n; i++) { t = a[i] + 0; for (j = i - 1; j >= 1 && a[j] + 0 > t; j--) a[j + 1] = a[j]; a[j + 1] = t }
      return (n % 2) ? a[(n + 1) / 2] : int((a[n / 2] + a[n / 2 + 1]) / 2)
    }
    NR == 1 || $6 == "quota-skip" || $6 == "unsupported" { if ($6 == "quota-skip") skipped[$4] = 1; next }
    {
      key = $4 SUBSEP $3; keys[key] = 1; tried[key]++
      if ($6 == "ok") { ok[key]++; run[key] = run[key] " " $7 }
      else if ($6 == "unreachable") { ok[key]++; unreach[key]++ }
      else { fails[key]++; hour = substr($1, 12, 2); bad[key] = bad[key] (bad[key] ? " " : "") hour "h:" $6 }
      if ($5 == "reachable") { rtried[key]++; if ($8 != "" && $8 + 0 <= 900) { rok[key]++; reach[key] = reach[key] " " $8 } }
    }
    END {
      printf "%-14s %-11s %8s %6s %10s %10s %10s\n", "type", "zone", "ok/tried", "ok%", "run(med s)", "conn(med s)", "conn<=15m"
      for (key in keys) {
        split(key, k, SUBSEP)
        pct = 100 * ok[key] / tried[key]
        conn = rtried[key] ? sprintf("%d/%d", rok[key], rtried[key]) : "-"
        printf "%-14s %-11s %8s %5.0f%% %10s %10s %10s\n", k[1], k[2], ok[key] + 0 "/" tried[key], pct, median(run[key]), median(reach[key]), conn
        if (!(k[1] in best) || pct > best[k[1]]) { best[k[1]] = pct; bestaz[k[1]] = k[2]; bestconn[k[1]] = rtried[key] ? 100 * rok[key] / rtried[key] : -1 }
      }
      print ""
      for (t in best) {
        verdict = (best[t] >= 80 && (bestconn[t] < 0 || bestconn[t] >= 80)) ? "MEETS" : "misses"
        conn = (bestconn[t] >= 0) ? sprintf(", %.0f%% connectable within 15 min", bestconn[t]) : " (no reachable-mode runs yet)"
        if (best[t] == 0) { printf "%s: no launch succeeded in any zone -> misses the 80%% bar\n", t; continue }
        printf "%s: best zone %s, %.0f%% of launches succeeded%s -> %s the 80%% bar\n", t, bestaz[t], best[t], conn, verdict
      }
      for (t in skipped) if (!(t in best)) printf "%s: not probed (quota too small)\n", t
      header = 0
      for (key in bad) { if (!header) { print "\nFailures by UTC hour:"; header = 1 }; split(key, k, SUBSEP); printf "  %s %s: %s\n", k[1], k[2], bad[key] }
    }' "$file"
}

# --- main ------------------------------------------------------------------------

main() {
  parse_args "$@"
  if [ -n "$SUMMARY" ]; then
    summarize "$SUMMARY"
    return 0
  fi
  command -v aws >/dev/null || $DRY_RUN || die "the AWS CLI is not installed" "install AWS CLI v2"

  load_subnets
  refuse_if_sessions_running
  load_quota
  if ! $DRY_RUN && [ ! -s "$CSV" ]; then echo "$CSV_HEADER" >"$CSV"; fi

  trap cleanup EXIT
  trap 'exit 130' INT TERM

  local round
  for ((round = 1; round <= ROUNDS; round++)); do
    log "round $round/$ROUNDS: ${TYPE_LIST[*]} in ${AZ_LIST[*]} ($MODE)"
    run_round
    if [ "$round" -lt "$ROUNDS" ]; then
      log "next round in $EVERY_MIN minutes"
      $DRY_RUN || sleep $((EVERY_MIN * 60))
    fi
  done
  $DRY_RUN || log "results appended to $CSV; summarize with: $0 --summary $CSV"
}

main "$@"
