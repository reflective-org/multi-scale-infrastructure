# Instance role for the dev boxes. Anyone with a shell on a box can use these
# credentials (the metadata hop limit is 2 so Docker containers work), so the
# role is deliberately tiny:
#   - SSM Session Manager (the only way in),
#   - publishing its own metrics into one CloudWatch namespace,
#   - reading the scientist registry (UIDs and public keys, nothing secret),
#   - reading the canned dataset, when one is configured.
# No EC2, Lambda, DynamoDB or Slack access.

resource "aws_iam_role" "box" {
  name_prefix = "${local.name_prefix}-box-"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "ec2.amazonaws.com" }
    }]
  })

  tags = local.tags
}

resource "aws_iam_role_policy_attachment" "box_ssm_core" {
  role       = aws_iam_role.box.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

locals {
  registry_param_arn = "arn:aws:ssm:${var.region}:${local.account_id}:parameter${local.registry_path}/*"

  box_policy_statements = concat(
    [
      {
        # Limited to one namespace; IAM can't limit the InstanceId dimension,
        # so someone with sudo on one box could publish metrics for another
        # box (e.g. to keep it from idle shutdown). Accepted: scientists are
        # trusted colleagues, and the time limit still applies.
        Sid       = "PublishOwnMetrics"
        Effect    = "Allow"
        Action    = ["cloudwatch:PutMetricData"]
        Resource  = "*"
        Condition = { StringEquals = { "cloudwatch:namespace" = local.metric_namespace } }
      },
      {
        Sid      = "ReadScientistRegistry"
        Effect   = "Allow"
        Action   = ["ssm:GetParameter"]
        Resource = local.registry_param_arn
      },
      {
        # AmazonSSMManagedInstanceCore allows reading every SSM parameter in
        # the account. A box runs whatever its scientist installs, so cut that
        # back to the registry.
        Sid         = "DenyOtherParameters"
        Effect      = "Deny"
        Action      = ["ssm:GetParameter", "ssm:GetParameters", "ssm:GetParametersByPath", "ssm:GetParameterHistory"]
        NotResource = local.registry_param_arn
      },
    ],
    flatten([for bucket in var.canned_data_bucket == null ? [] : [var.canned_data_bucket] : [
      {
        Sid       = "ListCannedData"
        Effect    = "Allow"
        Action    = ["s3:ListBucket"]
        Resource  = "arn:aws:s3:::${bucket}"
        Condition = { StringLike = { "s3:prefix" = ["${var.canned_data_prefix}*"] } }
      },
      {
        Sid      = "ReadCannedData"
        Effect   = "Allow"
        Action   = ["s3:GetObject"]
        Resource = "arn:aws:s3:::${bucket}/${var.canned_data_prefix}*"
      },
    ]]),
  )
}

resource "aws_iam_role_policy" "box" {
  name = "devbox-box"
  role = aws_iam_role.box.id
  policy = jsonencode({
    Version   = "2012-10-17"
    Statement = local.box_policy_statements
  })
}

resource "aws_iam_instance_profile" "box" {
  name_prefix = "${local.name_prefix}-box-"
  role        = aws_iam_role.box.name

  tags = local.tags
}
