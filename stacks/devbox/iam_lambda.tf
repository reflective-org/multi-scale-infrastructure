# Roles for the two Lambdas and the scheduler.
#
# ingress is internet-facing (its only authentication is Slack's signature),
# so it can do almost nothing: invoke the worker, read the Slack secret and
# the registry, write its logs.
#
# The worker can create, attach, snapshot and terminate EC2 resources, but
# only ones tagged Stack = devbox, and launch only the configured instance
# types from this stack's launch template.

locals {
  arn_instance  = "arn:aws:ec2:${var.region}:${local.account_id}:instance/*"
  arn_volume    = "arn:aws:ec2:${var.region}:${local.account_id}:volume/*"
  arn_snapshot  = "arn:aws:ec2:${var.region}::snapshot/*"
  arn_eni       = "arn:aws:ec2:${var.region}:${local.account_id}:network-interface/*"
  arn_image     = "arn:aws:ec2:${var.region}::image/*"
  arn_cr        = "arn:aws:ec2:${var.region}:${local.account_id}:capacity-reservation/*"
  registry_arns = ["arn:aws:ssm:${var.region}:${local.account_id}:parameter${local.registry_path}", "arn:aws:ssm:${var.region}:${local.account_id}:parameter${local.registry_path}/*"]

  instance_types = sort(distinct([for s in values(var.sizes) : s.instance_type]))
  stack_is_devbox = {
    "aws:ResourceTag/Stack" = local.stack_tag
  }

  lambda_assume = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "lambda.amazonaws.com" }
    }]
  })
}

# --- ingress ------------------------------------------------------------------------

resource "aws_iam_role" "ingress" {
  name_prefix        = "${local.name_prefix}-ingress-"
  assume_role_policy = local.lambda_assume

  tags = local.tags
}

locals {
  ingress_policy = {
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "HandOffToWorker"
        Effect   = "Allow"
        Action   = ["lambda:InvokeFunction"]
        Resource = aws_lambda_function.worker.arn
      },
      {
        Sid      = "SlackSecret"
        Effect   = "Allow"
        Action   = ["secretsmanager:GetSecretValue"]
        Resource = aws_secretsmanager_secret.slack.arn
      },
      {
        Sid      = "Registry"
        Effect   = "Allow"
        Action   = ["ssm:GetParametersByPath"]
        Resource = local.registry_arns
      },
      {
        Sid      = "Logs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.ingress.arn}:*"
      },
    ]
  }
}

resource "aws_iam_role_policy" "ingress" {
  name   = "devbox-ingress"
  role   = aws_iam_role.ingress.id
  policy = jsonencode(local.ingress_policy)
}

# --- worker -------------------------------------------------------------------------

resource "aws_iam_role" "worker" {
  name_prefix        = "${local.name_prefix}-worker-"
  assume_role_policy = local.lambda_assume

  tags = local.tags
}

locals {
  worker_policy = {
    Version = "2012-10-17"
    Statement = [
      # Launching: only from this launch template, only the configured
      # types, and only with Stack = devbox on the instance and its volumes.
      {
        Sid      = "LaunchInstance"
        Effect   = "Allow"
        Action   = ["ec2:RunInstances"]
        Resource = local.arn_instance
        Condition = {
          StringEquals = {
            "aws:RequestTag/Stack" = local.stack_tag
            "ec2:LaunchTemplate"   = aws_launch_template.box.arn
            "ec2:InstanceType"     = local.instance_types
          }
        }
      },
      {
        Sid       = "LaunchVolumes"
        Effect    = "Allow"
        Action    = ["ec2:RunInstances"]
        Resource  = local.arn_volume
        Condition = { StringEquals = { "aws:RequestTag/Stack" = local.stack_tag } }
      },
      {
        Sid    = "LaunchUsing"
        Effect = "Allow"
        Action = ["ec2:RunInstances"]
        Resource = concat(
          [aws_launch_template.box.arn, aws_security_group.box.arn, local.arn_image, local.arn_eni],
          [for s in values(aws_subnet.public) : s.arn],
        )
      },
      # Capacity blocks: only ones an admin opened to dev boxes by tag, so a
      # typed reservation ID can't take a slot from a training run.
      {
        Sid       = "LaunchIntoOpenedBlocks"
        Effect    = "Allow"
        Action    = ["ec2:RunInstances"]
        Resource  = local.arn_cr
        Condition = { StringEquals = { "aws:ResourceTag/devbox:allowed" = "true" } }
      },
      {
        Sid      = "TagOnCreate"
        Effect   = "Allow"
        Action   = ["ec2:CreateTags"]
        Resource = [local.arn_instance, local.arn_volume, local.arn_snapshot, local.arn_eni]
        Condition = {
          StringEquals = { "ec2:CreateAction" = ["RunInstances", "CreateVolume", "CreateSnapshot"] }
        }
      },
      # Zone moves retire the old home volume and promote the new one.
      {
        Sid      = "RetagHomeVolumes"
        Effect   = "Allow"
        Action   = ["ec2:CreateTags"]
        Resource = local.arn_volume
        Condition = {
          StringEquals                = local.stack_is_devbox
          "ForAllValues:StringEquals" = { "aws:TagKeys" = ["devbox:superseded-at", "devbox:home"] }
        }
      },
      {
        Sid      = "CreateEncryptedHomeVolumes"
        Effect   = "Allow"
        Action   = ["ec2:CreateVolume"]
        Resource = local.arn_volume
        Condition = {
          StringEquals = { "aws:RequestTag/Stack" = local.stack_tag }
          Bool         = { "ec2:Encrypted" = "true" }
        }
      },
      {
        Sid       = "RestoreFromDevboxSnapshots"
        Effect    = "Allow"
        Action    = ["ec2:CreateVolume"]
        Resource  = local.arn_snapshot
        Condition = { StringEquals = local.stack_is_devbox }
      },
      {
        Sid       = "SnapshotDevboxVolumes"
        Effect    = "Allow"
        Action    = ["ec2:CreateSnapshot"]
        Resource  = local.arn_volume
        Condition = { StringEquals = local.stack_is_devbox }
      },
      {
        Sid       = "CreateDevboxSnapshots"
        Effect    = "Allow"
        Action    = ["ec2:CreateSnapshot"]
        Resource  = local.arn_snapshot
        Condition = { StringEquals = { "aws:RequestTag/Stack" = local.stack_tag } }
      },
      {
        Sid       = "ManageDevboxResources"
        Effect    = "Allow"
        Action    = ["ec2:AttachVolume", "ec2:TerminateInstances", "ec2:DeleteVolume", "ec2:DeleteSnapshot"]
        Resource  = [local.arn_instance, local.arn_volume, local.arn_snapshot]
        Condition = { StringEquals = local.stack_is_devbox }
      },
      {
        Sid    = "Describe"
        Effect = "Allow"
        Action = [
          "ec2:DescribeCapacityReservations",
          "ec2:DescribeInstanceTypeOfferings",
          "ec2:DescribeInstances",
          "ec2:DescribeSnapshots",
          "ec2:DescribeVolumes",
        ]
        Resource = "*"
      },
      {
        Sid       = "PassBoxRole"
        Effect    = "Allow"
        Action    = ["iam:PassRole"]
        Resource  = aws_iam_role.box.arn
        Condition = { StringEquals = { "iam:PassedToService" = "ec2.amazonaws.com" } }
      },
      {
        Sid      = "Sessions"
        Effect   = "Allow"
        Action   = ["dynamodb:GetItem", "dynamodb:Scan", "dynamodb:UpdateItem"]
        Resource = aws_dynamodb_table.sessions.arn
      },
      {
        Sid      = "ReadBoxMetrics"
        Effect   = "Allow"
        Action   = ["cloudwatch:GetMetricData"]
        Resource = "*"
      },
      {
        Sid      = "SlackSecret"
        Effect   = "Allow"
        Action   = ["secretsmanager:GetSecretValue"]
        Resource = aws_secretsmanager_secret.slack.arn
      },
      {
        Sid      = "Registry"
        Effect   = "Allow"
        Action   = ["ssm:GetParametersByPath"]
        Resource = local.registry_arns
      },
      {
        Sid      = "Logs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.worker.arn}:*"
      },
    ]
  }
}

resource "aws_iam_role_policy" "worker" {
  name   = "devbox-worker"
  role   = aws_iam_role.worker.id
  policy = jsonencode(local.worker_policy)
}

# --- scheduler ----------------------------------------------------------------------

resource "aws_iam_role" "scheduler" {
  name_prefix = "${local.name_prefix}-tick-"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "scheduler.amazonaws.com" }
      Condition = { StringEquals = { "aws:SourceAccount" = local.account_id } }
    }]
  })

  tags = local.tags
}

resource "aws_iam_role_policy" "scheduler" {
  name = "devbox-tick"
  role = aws_iam_role.scheduler.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["lambda:InvokeFunction"]
      Resource = aws_lambda_function.worker.arn
    }]
  })
}
