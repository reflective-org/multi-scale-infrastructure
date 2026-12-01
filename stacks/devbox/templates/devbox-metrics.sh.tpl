#!/usr/bin/env bash
# /usr/local/bin/devbox-metrics: run every minute by devbox-metrics.timer.
# Publishes three activity signals for this box to CloudWatch, which the
# worker Lambda reads to decide whether the box is idle:
#   GPUUtilMax   busiest GPU's utilization, percent
#   BusyCores    CPU cores more than half busy since the last run
#   NetworkMbps  network throughput in plus out, megabits per second
# It also warns logged-in users on the box itself when the box looks idle, so
# someone editing code without the GPUs isn't surprised by a Slack-only nudge.
set -uo pipefail

REGION="${region}"
NAMESPACE="${metric_namespace}"
IDLE_GPU_PCT="${idle_gpu_threshold_pct}"
IDLE_BUSY_CORES="${idle_busy_cores}"
IDLE_NET_MBPS="${idle_network_mbps}"
IDLE_MINUTES="${idle_minutes}"
GRACE_MINUTES="${idle_grace_minutes}"
STATE="$${DEVBOX_METRICS_STATE:-/run/devbox-metrics}"

mkdir -p "$STATE"

instance_id() {
  if [ ! -s "$STATE/instance-id" ]; then
    local token
    token="$(curl -sSf -X PUT -H 'X-aws-ec2-metadata-token-ttl-seconds: 60' \
      http://169.254.169.254/latest/api/token)" || return 1
    curl -sSf -H "X-aws-ec2-metadata-token: $token" \
      http://169.254.169.254/latest/meta-data/instance-id >"$STATE/instance-id" || return 1
  fi
  cat "$STATE/instance-id"
}

gpu_util_max() {
  local v
  v="$(nvidia-smi --query-gpu=utilization.gpu --format=csv,noheader,nounits 2>/dev/null | sort -n | tail -n 1 | tr -dc '0-9')"
  echo "$${v:-0}"
}

# Counts cores whose busy share since the previous sample exceeds one half.
busy_cores() {
  local now_file="$STATE/cpu.now" prev_file="$STATE/cpu.prev"
  grep '^cpu[0-9]' /proc/stat >"$now_file"
  if [ -f "$prev_file" ]; then
    awk 'NR == FNR { t[$1] = $2+$3+$4+$5+$6+$7+$8+$9; i[$1] = $5+$6; next }
         { tt = $2+$3+$4+$5+$6+$7+$8+$9; ii = $5+$6; dt = tt - t[$1]; di = ii - i[$1]
           if (dt > 0 && (dt - di) / dt > 0.5) n++ }
         END { print n + 0 }' "$prev_file" "$now_file"
  else
    echo 0
  fi
  mv "$now_file" "$prev_file"
}

network_mbps() {
  local now bytes prev_t prev_b
  now="$(date +%s)"
  bytes="$(sed 's/:/ /' /proc/net/dev | awk 'NR > 2 && $1 != "lo" { s += $2 + $10 } END { printf "%.0f", s }')"
  if [ -f "$STATE/net.prev" ]; then
    read -r prev_t prev_b <"$STATE/net.prev"
    echo "$now $bytes" >"$STATE/net.prev"
    awk -v b="$bytes" -v pb="$prev_b" -v t="$now" -v pt="$prev_t" \
      'BEGIN { d = b - pb; s = t - pt; if (d < 0 || s <= 0) print 0; else printf "%.3f", d * 8 / s / 1000000 }'
  else
    echo "$now $bytes" >"$STATE/net.prev"
    echo 0
  fi
}

main() {
  local iid gpu cores mbps idle count
  iid="$(instance_id)" || exit 1
  gpu="$(gpu_util_max)"
  cores="$(busy_cores)"
  mbps="$(network_mbps)"

  aws cloudwatch put-metric-data --region "$REGION" --namespace "$NAMESPACE" --metric-data \
    "[{\"MetricName\":\"GPUUtilMax\",\"Dimensions\":[{\"Name\":\"InstanceId\",\"Value\":\"$iid\"}],\"Value\":$gpu,\"Unit\":\"Percent\"},
      {\"MetricName\":\"BusyCores\",\"Dimensions\":[{\"Name\":\"InstanceId\",\"Value\":\"$iid\"}],\"Value\":$cores,\"Unit\":\"Count\"},
      {\"MetricName\":\"NetworkMbps\",\"Dimensions\":[{\"Name\":\"InstanceId\",\"Value\":\"$iid\"}],\"Value\":$mbps,\"Unit\":\"Megabits/Second\"}]"

  idle="$(awk -v g="$gpu" -v c="$cores" -v m="$mbps" -v G="$IDLE_GPU_PCT" -v C="$IDLE_BUSY_CORES" -v M="$IDLE_NET_MBPS" \
    'BEGIN { print (g < G && c < C && m < M) ? 1 : 0 }')"
  count=0
  [ -f "$STATE/idle-minutes" ] && count="$(cat "$STATE/idle-minutes")"
  if [ "$idle" = 1 ]; then count=$((count + 1)); else count=0; fi
  echo "$count" >"$STATE/idle-minutes"

  if [ "$count" -eq "$IDLE_MINUTES" ]; then
    wall "This dev box has looked idle for $IDLE_MINUTES minutes (no GPU, CPU or network activity). Its owner has a Slack message with a Snooze button; without a snooze it terminates in about $GRACE_MINUTES minutes. Your home directory is kept; ~/scratch is erased."
  fi
}

main
