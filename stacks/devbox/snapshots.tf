# Daily snapshots of every home volume, by tag. Home volumes are created by
# the worker with devbox:home = true; this policy finds them wherever they
# are. Retention is by age, so snapshots of a volume that was moved to another
# zone (and later deleted) still expire instead of lingering forever.

resource "aws_iam_role" "dlm" {
  name_prefix = "${local.name_prefix}-dlm-"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "dlm.amazonaws.com" }
    }]
  })

  tags = local.tags
}

resource "aws_iam_role_policy_attachment" "dlm" {
  role       = aws_iam_role.dlm.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSDataLifecycleManagerServiceRole"
}

resource "aws_dlm_lifecycle_policy" "home" {
  description        = "${local.name_prefix} daily home-volume snapshots"
  execution_role_arn = aws_iam_role.dlm.arn
  state              = "ENABLED"

  policy_details {
    resource_types = ["VOLUME"]
    target_tags = {
      "devbox:home" = "true"
    }

    schedule {
      name      = "daily"
      copy_tags = true

      create_rule {
        interval      = 24
        interval_unit = "HOURS"
        times         = [var.snapshot_time_utc]
      }

      retain_rule {
        interval      = var.snapshot_retention_days
        interval_unit = "DAYS"
      }

      tags_to_add = {
        "devbox:snapshot" = "daily"
      }
    }
  }

  tags = local.tags
}
