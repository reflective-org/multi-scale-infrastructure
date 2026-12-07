# The policy a scientist's own AWS identity needs to connect to their box.
# This stack creates it; an admin attaches it and sets the principal tag
# devbox-user = <username> on the scientist's IAM user, or maps it from an IAM
# Identity Center attribute (docs/devbox.md, "Onboarding a scientist").
#
# The tag is the whole access rule: a scientist can open a Session Manager
# tunnel only to an instance whose Owner tag equals their devbox-user tag.

resource "aws_iam_policy" "scientist" {
  name        = "${local.name_prefix}-scientist"
  description = "Connect to your own dev box over SSM Session Manager (stacks/devbox)"
  policy      = jsonencode(local.scientist_policy)

  tags = local.tags
}

locals {
  scientist_policy = {
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "SshToOwnBox"
        Effect   = "Allow"
        Action   = ["ssm:StartSession"]
        Resource = "arn:aws:ec2:${var.region}:${local.account_id}:instance/*"
        Condition = {
          StringEquals = {
            "ssm:resourceTag/Owner" = "$${aws:PrincipalTag/devbox-user}"
            "ssm:resourceTag/Stack" = local.stack_tag
          }
          BoolIfExists = { "ssm:SessionDocumentAccessCheck" = "true" }
        }
      },
      {
        Sid      = "SshDocument"
        Effect   = "Allow"
        Action   = ["ssm:StartSession"]
        Resource = "arn:aws:ssm:${var.region}::document/AWS-StartSSHSession"
      },
      {
        Sid      = "OwnSessions"
        Effect   = "Allow"
        Action   = ["ssm:ResumeSession", "ssm:TerminateSession"]
        Resource = "arn:aws:ssm:${var.region}:${local.account_id}:session/*"
        Condition = {
          StringLike = { "ssm:resourceTag/aws:ssmmessages:session-id" = ["$${aws:userid}"] }
        }
      },
      {
        Sid      = "FindOwnBox"
        Effect   = "Allow"
        Action   = ["ec2:DescribeInstances"]
        Resource = "*"
      },
    ]
  }
}
