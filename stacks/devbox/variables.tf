# ---------------------------------------------------------------------------
# Core
# ---------------------------------------------------------------------------

variable "region" {
  description = "AWS region. Sessions, home volumes and the quota all live here."
  type        = string
  default     = "us-east-2"
}

variable "environment" {
  description = "Value of the Environment tag on every resource."
  type        = string
  default     = "production"
}

variable "tags" {
  description = "Extra tags merged onto every resource. Org, Team, Project, Environment, Stack and ManagedBy are set by the stack and win over these."
  type        = map(string)
  default     = {}

  # Session instances expose their tags through instance metadata (the boot
  # script reads Owner from there), and EC2 then refuses tag keys with other
  # characters at launch.
  validation {
    condition     = alltrue([for k in keys(var.tags) : can(regex("^[A-Za-z0-9+=._:@-]+$", k))])
    error_message = "Tag keys may use only letters, digits and + - = . , _ : @ (instance-metadata tags rule)."
  }
}

# ---------------------------------------------------------------------------
# Networking
# ---------------------------------------------------------------------------

variable "vpc_cidr" {
  description = "CIDR block for the stack's self-contained VPC."
  type        = string
  default     = "10.30.0.0/16"

  validation {
    condition     = can(cidrhost(var.vpc_cidr, 0))
    error_message = "vpc_cidr must be a valid CIDR block, e.g. \"10.30.0.0/16\"."
  }
}

variable "subnet_azs" {
  description = "AZ suffixes to build one public subnet in. Sessions and home volumes can only live in these zones. List only zones that offer your instance types (docs/devbox.md shows the check)."
  type        = list(string)
  default     = ["a", "b", "c"]

  validation {
    condition     = length(var.subnet_azs) > 0 && length(var.subnet_azs) <= 6 && alltrue([for s in var.subnet_azs : can(regex("^[a-z]$", s))])
    error_message = "subnet_azs must list 1-6 single-letter AZ suffixes, e.g. [\"a\", \"b\"]."
  }

  validation {
    condition     = length(distinct(var.subnet_azs)) == length(var.subnet_azs)
    error_message = "subnet_azs must not repeat a suffix."
  }
}

# ---------------------------------------------------------------------------
# Session sizes
# ---------------------------------------------------------------------------

variable "sizes" {
  description = "Box sizes a scientist can ask for with `/gpu up <size>`. P types (p4d, p5) and G types (g5, g6, g6e) count against separate On-Demand vCPU quotas. hourly_usd is the on-demand rate, used only for the cost shown by `/gpu status`. The worker may launch only these instance types (IAM enforces it)."
  type = map(object({
    instance_type = string
    gpus          = string
    hourly_usd    = number
  }))
  default = {
    a100 = {
      instance_type = "p4d.24xlarge"
      gpus          = "8×A100 40GB"
      hourly_usd    = 21.96
    }
    h100 = {
      instance_type = "p5.48xlarge"
      gpus          = "8×H100 80GB"
      hourly_usd    = 55.04
    }
    small = {
      instance_type = "p5.4xlarge"
      gpus          = "1×H100 80GB"
      hourly_usd    = 6.88
    }
    # G family: a separate quota (On-Demand G and VT, L-DB2E81BA) and usually
    # far easier to get than P. For everyday development and small runs.
    l40s = {
      instance_type = "g6e.4xlarge"
      gpus          = "1×L40S 48GB"
      hourly_usd    = 3.00
    }
    l40s4 = {
      instance_type = "g6e.12xlarge"
      gpus          = "4×L40S 48GB"
      hourly_usd    = 10.49
    }
  }

  validation {
    condition     = length(var.sizes) > 0 && alltrue([for k in keys(var.sizes) : can(regex("^[a-z][a-z0-9-]{0,19}$", k)) && !contains(["block", "help", "status", "down", "up"], k)])
    error_message = "Size names must be 1-20 lowercase letters, digits or dashes, starting with a letter, and must not be a command word (block, help, status, down, up)."
  }

  validation {
    condition     = alltrue([for v in values(var.sizes) : can(regex("^[a-z][a-z0-9-]*\\.[a-z0-9]+$", v.instance_type)) && v.hourly_usd >= 0])
    error_message = "Each size needs an instance_type like \"p4d.24xlarge\" and a non-negative hourly_usd."
  }
}

variable "default_size" {
  description = "Size used by a bare `/gpu up`. a100 (p4d.24xlarge, 96 vCPUs) fits under the account's current 128-vCPU On-Demand P quota; switch to h100 once the quota reaches 192, or to l40s if P capacity stays scarce and the G quota is raised."
  type        = string
  default     = "a100"

  validation {
    condition     = contains(keys(var.sizes), var.default_size)
    error_message = "default_size must be one of the keys of sizes."
  }
}

# ---------------------------------------------------------------------------
# Scientists (the registry)
# ---------------------------------------------------------------------------

variable "scientists" {
  description = <<-EOT
    Scientists allowed to use the service, keyed by Linux username. None of
    this is secret: it is written to SSM parameters and to state.
      uid                 - fixed Linux UID/GID on every box (2000-59999, unique)
      slack_user_id       - their Slack member ID (U... or W...)
      home_volume_gib     - size of their persistent home volume (gp3)
      preferred_az_suffix - zone for their first home volume; one of subnet_azs
      ssh_public_key      - public key VS Code connects with (ssh-ed25519 or ssh-rsa)
      admin               - may see and stop everyone's sessions
  EOT
  type = map(object({
    uid                 = number
    slack_user_id       = string
    home_volume_gib     = number
    preferred_az_suffix = string
    ssh_public_key      = string
    admin               = optional(bool, false)
  }))
  default = {}

  validation {
    condition     = alltrue([for k in keys(var.scientists) : can(regex("^[a-z_][a-z0-9_-]{0,30}$", k))])
    error_message = "Usernames must be lowercase Linux usernames: ^[a-z_][a-z0-9_-]{0,30}$."
  }

  validation {
    condition     = length(distinct([for s in values(var.scientists) : s.uid])) == length(var.scientists) && alltrue([for s in values(var.scientists) : s.uid >= 2000 && s.uid <= 59999 && floor(s.uid) == s.uid])
    error_message = "Each scientist needs a unique whole-number uid between 2000 and 59999."
  }

  validation {
    condition     = length(distinct([for s in values(var.scientists) : s.slack_user_id])) == length(var.scientists) && alltrue([for s in values(var.scientists) : can(regex("^[UW][A-Z0-9]{2,}$", s.slack_user_id))])
    error_message = "Each scientist needs a unique Slack member ID like U012AB3CD."
  }

  validation {
    condition     = alltrue([for s in values(var.scientists) : s.home_volume_gib >= 100 && s.home_volume_gib <= 16384])
    error_message = "home_volume_gib must be between 100 and 16384."
  }

  validation {
    condition     = alltrue([for s in values(var.scientists) : contains(var.subnet_azs, s.preferred_az_suffix)])
    error_message = "Each preferred_az_suffix must be one of subnet_azs."
  }

  validation {
    condition     = alltrue([for s in values(var.scientists) : can(regex("^(ssh-ed25519|ssh-rsa) [A-Za-z0-9+/=]+( .*)?$", s.ssh_public_key))])
    error_message = "ssh_public_key must be a single ssh-ed25519 or ssh-rsa public key line."
  }
}

# ---------------------------------------------------------------------------
# Slack (identifiers only; the signing secret and bot token are never here)
# ---------------------------------------------------------------------------

variable "slack_team_id" {
  description = "Slack workspace ID (T...). Requests from any other workspace are rejected. Not a secret."
  type        = string

  validation {
    condition     = can(regex("^T[A-Z0-9]{2,}$", var.slack_team_id))
    error_message = "slack_team_id must look like T012AB3CD."
  }
}

variable "slack_app_id" {
  description = "Slack app ID (A...) of the dev-box app. Requests from any other app are rejected. Not a secret."
  type        = string

  validation {
    condition     = can(regex("^A[A-Z0-9]{2,}$", var.slack_app_id))
    error_message = "slack_app_id must look like A012AB3CD."
  }
}

# ---------------------------------------------------------------------------
# Instance
# ---------------------------------------------------------------------------

variable "ami_id" {
  description = "Explicit AMI ID. Leave null to use the current AL2023 Deep Learning Base GPU AMI. After the first apply, copy the resolved_ami_id output here so later applies (adding a scientist, say) don't silently move every box to a new GPU driver."
  type        = string
  default     = null

  validation {
    condition     = var.ami_id == null || can(regex("^ami-[0-9a-f]{8,17}$", var.ami_id))
    error_message = "ami_id must be null or look like ami-0123456789abcdef0."
  }
}

variable "root_volume_size_gib" {
  description = "Root volume size in GiB (encrypted gp3, deleted with the box). The Deep Learning AMI needs at least 100."
  type        = number
  default     = 150

  validation {
    condition     = var.root_volume_size_gib >= 100
    error_message = "root_volume_size_gib must be at least 100: the Deep Learning AMI needs the headroom."
  }
}

variable "canned_data_bucket" {
  description = "S3 bucket holding the shared canned dataset, copied to each box's local NVMe at boot. null skips the copy."
  type        = string
  default     = null

  validation {
    condition     = var.canned_data_bucket == null || can(regex("^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", var.canned_data_bucket))
    error_message = "canned_data_bucket must be a bare S3 bucket name (no s3:// prefix)."
  }
}

variable "canned_data_prefix" {
  description = "Key prefix of the canned dataset inside canned_data_bucket, without a leading slash. Empty copies the whole bucket."
  type        = string
  default     = ""

  validation {
    condition     = can(regex("^([A-Za-z0-9._-]+/)*[A-Za-z0-9._-]*$", var.canned_data_prefix)) && !strcontains(var.canned_data_prefix, "..")
    error_message = "canned_data_prefix must be a plain key prefix (letters, digits, . _ - and /), without a leading slash or \"..\"."
  }
}

# ---------------------------------------------------------------------------
# Cost safety
# ---------------------------------------------------------------------------

variable "idle_minutes" {
  description = "Minutes a box must look idle (GPU, busy cores and network all below their thresholds) before its owner is nudged."
  type        = number
  default     = 60

  validation {
    condition     = var.idle_minutes >= 15 && var.idle_minutes <= 720
    error_message = "idle_minutes must be between 15 and 720."
  }
}

variable "idle_gpu_threshold_pct" {
  description = "Highest single-GPU utilization (percent) that still counts as idle."
  type        = number
  default     = 5

  validation {
    condition     = var.idle_gpu_threshold_pct >= 0 && var.idle_gpu_threshold_pct < 100
    error_message = "idle_gpu_threshold_pct must be in [0, 100)."
  }
}

variable "idle_busy_cores" {
  description = "A box with this many or more CPU cores over 50% busy is not idle. 1 means any single busy core (one-threaded data prep) keeps the box alive."
  type        = number
  default     = 1

  validation {
    condition     = var.idle_busy_cores >= 1
    error_message = "idle_busy_cores must be at least 1."
  }
}

variable "idle_network_mbps" {
  description = "Network throughput (megabits per second, in plus out) at or above which a box is not idle, so downloads and syncs keep it alive."
  type        = number
  default     = 5

  validation {
    condition     = var.idle_network_mbps > 0
    error_message = "idle_network_mbps must be positive."
  }
}

variable "idle_grace_minutes" {
  description = "Minutes after the idle nudge before an unanswered box is terminated."
  type        = number
  default     = 30

  validation {
    condition     = var.idle_grace_minutes >= 10
    error_message = "idle_grace_minutes must be at least 10."
  }
}

variable "snooze_minutes" {
  description = "How long one Snooze click defers idle termination."
  type        = number
  default     = 120

  validation {
    condition     = var.snooze_minutes >= 15 && var.snooze_minutes <= 720
    error_message = "snooze_minutes must be between 15 and 720."
  }
}

variable "max_snoozes" {
  description = "Snoozes allowed per session."
  type        = number
  default     = 3

  validation {
    condition     = var.max_snoozes >= 0 && var.max_snoozes <= 20
    error_message = "max_snoozes must be between 0 and 20."
  }
}

variable "max_session_hours" {
  description = "Hard limit on a session's lifetime, idle or not. Warnings go out 60 and 15 minutes before."
  type        = number
  default     = 48

  validation {
    condition     = var.max_session_hours >= 2 && var.max_session_hours <= 336
    error_message = "max_session_hours must be between 2 and 336."
  }
}

variable "boot_timeout_minutes" {
  description = "A box that hasn't finished booting this long after launch is terminated, and its owner and the admins are told."
  type        = number
  default     = 25

  validation {
    condition     = var.boot_timeout_minutes >= 10 && var.boot_timeout_minutes <= 60
    error_message = "boot_timeout_minutes must be between 10 and 60."
  }
}

variable "tick_minutes" {
  description = "How often the worker's scheduled check runs (idle, lifetime, readiness, stuck sessions, cleanup). Also the worst-case delay of the \"ready\" message."
  type        = number
  default     = 2

  validation {
    condition     = var.tick_minutes >= 1 && var.tick_minutes <= 10 && floor(var.tick_minutes) == var.tick_minutes
    error_message = "tick_minutes must be a whole number between 1 and 10."
  }
}

# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------

variable "snapshot_retention_days" {
  description = "Days the daily home-volume snapshots are kept."
  type        = number
  default     = 14

  validation {
    condition     = var.snapshot_retention_days >= 1 && var.snapshot_retention_days <= 365
    error_message = "snapshot_retention_days must be between 1 and 365."
  }
}

variable "snapshot_time_utc" {
  description = "Time of day (UTC, HH:MM) for the daily home-volume snapshots."
  type        = string
  default     = "07:00"

  validation {
    condition     = can(regex("^([01][0-9]|2[0-3]):[0-5][0-9]$", var.snapshot_time_utc))
    error_message = "snapshot_time_utc must be HH:MM in 24-hour UTC."
  }
}

variable "superseded_volume_retention_days" {
  description = "Days a home volume left behind by a zone move (and the move's snapshot) is kept before the worker deletes it."
  type        = number
  default     = 14

  validation {
    condition     = var.superseded_volume_retention_days >= 1
    error_message = "superseded_volume_retention_days must be at least 1."
  }
}

variable "volume_initialization_rate_mibps" {
  description = "Provisioned initialization rate (MiB/s) for a home volume restored by a zone move. Billed per GiB restored."
  type        = number
  default     = 300

  validation {
    condition     = var.volume_initialization_rate_mibps >= 100 && var.volume_initialization_rate_mibps <= 300
    error_message = "volume_initialization_rate_mibps must be between 100 and 300."
  }
}

# ---------------------------------------------------------------------------
# Operations
# ---------------------------------------------------------------------------

variable "log_retention_days" {
  description = "Retention for the two Lambda log groups."
  type        = number
  default     = 90

  validation {
    condition     = contains([1, 3, 5, 7, 14, 30, 60, 90, 120, 150, 180, 365, 400, 545, 731, 1096, 1827, 2192, 2557, 2922, 3288, 3653], var.log_retention_days)
    error_message = "log_retention_days must be a CloudWatch Logs retention value (1, 3, 5, 7, 14, 30, 60, 90, ...)."
  }
}
