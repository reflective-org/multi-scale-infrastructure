# Durable state the Lambdas read and write. Terraform owns the containers;
# the worker owns the rows, the instances and the home volumes.

# --- scientist registry -------------------------------------------------------
# One String parameter per scientist. Nothing here is secret: a UID, a Slack
# member ID, a volume size, a preferred zone and a public key.
resource "aws_ssm_parameter" "scientist" {
  for_each = var.scientists

  name        = "${local.registry_path}/${each.key}"
  description = "Dev-box registry entry for ${each.key} (stacks/devbox)"
  type        = "String"
  value = jsonencode({
    username        = each.key
    uid             = each.value.uid
    slack_user_id   = each.value.slack_user_id
    home_volume_gib = each.value.home_volume_gib
    preferred_az    = "${var.region}${each.value.preferred_az_suffix}"
    ssh_public_key  = each.value.ssh_public_key
    admin           = each.value.admin
  })

  tags = local.tags
}

# --- sessions -----------------------------------------------------------------
# One row per scientist: session state, the canonical home volume and its
# zone, nudge and snooze bookkeeping, and any pending zone move. Every state
# change is a conditional write, which is what stops a double-click or a
# retried request from launching a second box.
#
# Deletion protection is on: the table holds the only record of which volume
# is each scientist's home. `tofu destroy` stops here until you turn it off
# (docs/devbox.md, "Tearing down").
resource "aws_dynamodb_table" "sessions" {
  name         = "${local.name_prefix}-sessions"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "username"

  attribute {
    name = "username"
    type = "S"
  }

  point_in_time_recovery {
    enabled = true
  }

  server_side_encryption {
    enabled = true
  }

  deletion_protection_enabled = true

  tags = local.tags
}

# --- Slack credentials ----------------------------------------------------------
# The container only. Its value, {"signing_secret": ..., "bot_token": ...}, is
# set once by an operator with `aws secretsmanager put-secret-value`
# (docs/devbox.md), so it never appears in this repository or in state. There
# is deliberately no aws_secretsmanager_secret_version resource anywhere in
# this stack, and the Lambdas get only this secret's ARN.
#
# The default 30-day recovery window is kept: a destroyed-and-recreated stack
# must restore the secret rather than recreate it (docs/devbox.md).
#trivy:ignore:AVD-AWS-0098
resource "aws_secretsmanager_secret" "slack" {
  name        = "${local.name_prefix}/slack"
  description = "Slack signing secret and bot token for the dev-box app. Value set out of band; never in OpenTofu."

  tags = local.tags
}
