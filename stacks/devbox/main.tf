# On-demand GPU dev boxes, driven from Slack (docs/devbox.md).
#
# This stack owns only the durable pieces: network, security group, IAM, the
# launch template, the session table, the scientist registry, the snapshot
# policy, the two Lambdas and their triggers. Session instances, home volumes
# and zone moves are created and deleted by the worker Lambda, so they never
# appear in state: `tofu apply` and `tofu destroy` cannot touch scientist data.
#
# Self-contained: no dependency on any other stack's state. One devbox per
# account and region (several resources use fixed names; see local.name_prefix).

provider "aws" {
  region = var.region
}

data "aws_caller_identity" "current" {}

locals {
  # Fixed names (Lambda functions, table, secret, registry path) all start
  # with this, which is what limits the stack to one copy per account+region.
  name_prefix = "multi-scale-devbox"

  account_id = data.aws_caller_identity.current.account_id

  # Every tag-scoped IAM grant (iam_lambda.tf, iam_scientist.tf) keys on
  # Stack = devbox, so this value is load-bearing; don't override it.
  stack_tag = "devbox"

  tags = merge(
    var.tags,
    {
      Org         = "data-infra"
      Team        = "multi-scale"
      Project     = "multi-scale-devbox"
      Environment = var.environment
      Stack       = local.stack_tag
      ManagedBy   = "opentofu"
    },
  )

  # Scientist registry: one SSM String parameter per scientist under this
  # path (state.tf). Read by the Lambdas and by the box's boot script.
  registry_path = "/${local.name_prefix}/scientists"

  # Custom CloudWatch metrics published by each box (idle signals and the
  # boot-complete marker) live in this namespace.
  metric_namespace = "MultiScale/Devbox"

  # Device name the worker attaches the home volume as. On Nitro instances it
  # surfaces as an NVMe disk; the boot script finds it by volume ID instead.
  home_device_name = "/dev/sdf"

  azs = [for s in var.subnet_azs : "${var.region}${s}"]
}
