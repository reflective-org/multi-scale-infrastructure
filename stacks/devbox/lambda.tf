# The two Lambdas, the public Function URL Slack calls, the EC2 event rule and
# the scheduled tick. The code is stdlib Python in lambda/src, zipped at plan
# time; there is no build step and no third-party package.

data "archive_file" "lambda" {
  type        = "zip"
  source_dir  = "${path.module}/lambda/src"
  output_path = "${path.module}/.build/devbox-lambda.zip"
  excludes    = ["**/__pycache__/**", "**/*.pyc"]
}

locals {
  lambda_runtime = "python3.14"

  common_env = {
    SECRET_ARN    = aws_secretsmanager_secret.slack.arn
    REGISTRY_PATH = local.registry_path
    SIZES         = jsonencode(var.sizes)
    DEFAULT_SIZE  = var.default_size
  }

  tick_expression = var.tick_minutes == 1 ? "rate(1 minute)" : "rate(${var.tick_minutes} minutes)"
}

# Log groups exist before the functions, so retention applies from the first
# invocation and `tofu destroy` removes them.
resource "aws_cloudwatch_log_group" "ingress" {
  name              = "/aws/lambda/${local.name_prefix}-ingress"
  retention_in_days = var.log_retention_days

  tags = local.tags
}

resource "aws_cloudwatch_log_group" "worker" {
  name              = "/aws/lambda/${local.name_prefix}-worker"
  retention_in_days = var.log_retention_days

  tags = local.tags
}

# --- ingress ------------------------------------------------------------------------

resource "aws_lambda_function" "ingress" {
  function_name    = "${local.name_prefix}-ingress"
  description      = "Slack entry point for dev boxes: verify, ack, hand off"
  role             = aws_iam_role.ingress.arn
  runtime          = local.lambda_runtime
  architectures    = ["arm64"]
  handler          = "devbox.ingress.handler"
  filename         = data.archive_file.lambda.output_path
  source_code_hash = data.archive_file.lambda.output_base64sha256
  memory_size      = 512
  timeout          = 10

  # Identifiers and ARNs only. The Slack signing secret and bot token are
  # read from Secrets Manager at runtime, never placed here.
  environment {
    variables = merge(local.common_env, {
      WORKER_FUNCTION = aws_lambda_function.worker.function_name
      SLACK_TEAM_ID   = var.slack_team_id
      SLACK_APP_ID    = var.slack_app_id
    })
  }

  tags = local.tags

  depends_on = [aws_cloudwatch_log_group.ingress, aws_iam_role_policy.ingress]
}

# Public URL with no AWS auth: Slack can't sign AWS requests. Every request is
# authenticated by its Slack signature inside the function instead.
resource "aws_lambda_function_url" "ingress" {
  function_name      = aws_lambda_function.ingress.function_name
  authorization_type = "NONE"
}

# A public Function URL needs both statements (since October 2025).
resource "aws_lambda_permission" "url_invoke_url" {
  statement_id           = "AllowPublicFunctionUrl"
  action                 = "lambda:InvokeFunctionUrl"
  function_name          = aws_lambda_function.ingress.function_name
  principal              = "*"
  function_url_auth_type = "NONE"
}

resource "aws_lambda_permission" "url_invoke_function" {
  statement_id             = "AllowInvokeViaFunctionUrl"
  action                   = "lambda:InvokeFunction"
  function_name            = aws_lambda_function.ingress.function_name
  principal                = "*"
  invoked_via_function_url = true
}

# --- worker -------------------------------------------------------------------------

resource "aws_lambda_function" "worker" {
  function_name    = "${local.name_prefix}-worker"
  description      = "Dev-box session engine: commands, EC2 events, scheduled tick"
  role             = aws_iam_role.worker.arn
  runtime          = local.lambda_runtime
  architectures    = ["arm64"]
  handler          = "devbox.worker.handler"
  filename         = data.archive_file.lambda.output_path
  source_code_hash = data.archive_file.lambda.output_base64sha256
  memory_size      = 512
  timeout          = 300

  environment {
    variables = merge(local.common_env, {
      TABLE_NAME                = aws_dynamodb_table.sessions.name
      LAUNCH_TEMPLATE_ID        = aws_launch_template.box.id
      SUBNETS_BY_AZ             = jsonencode({ for az, s in aws_subnet.public : az => s.id })
      BASE_TAGS                 = jsonencode(local.tags)
      METRIC_NAMESPACE          = local.metric_namespace
      HOME_DEVICE_NAME          = local.home_device_name
      IDLE_MINUTES              = tostring(var.idle_minutes)
      IDLE_GPU_PCT              = tostring(var.idle_gpu_threshold_pct)
      IDLE_BUSY_CORES           = tostring(var.idle_busy_cores)
      IDLE_NETWORK_MBPS         = tostring(var.idle_network_mbps)
      IDLE_GRACE_MINUTES        = tostring(var.idle_grace_minutes)
      SNOOZE_MINUTES            = tostring(var.snooze_minutes)
      MAX_SNOOZES               = tostring(var.max_snoozes)
      MAX_SESSION_HOURS         = tostring(var.max_session_hours)
      BOOT_TIMEOUT_MINUTES      = tostring(var.boot_timeout_minutes)
      SUPERSEDED_RETENTION_DAYS = tostring(var.superseded_volume_retention_days)
      VOLUME_INIT_RATE_MIBPS    = tostring(var.volume_initialization_rate_mibps)
    })
  }

  tags = local.tags

  depends_on = [aws_cloudwatch_log_group.worker, aws_iam_role_policy.worker]
}

# Never retry a failed async invocation: a replayed `/gpu up` must not launch
# twice. The tick reconciles whatever a failed invocation left half-done.
resource "aws_lambda_function_event_invoke_config" "worker" {
  function_name                = aws_lambda_function.worker.function_name
  maximum_retry_attempts       = 0
  maximum_event_age_in_seconds = 300
}

# --- EC2 state changes -> worker ------------------------------------------------------
# Events don't carry tags, so the worker looks each instance up and ignores
# anything without Stack = devbox.

resource "aws_cloudwatch_event_rule" "instance_state" {
  name        = "${local.name_prefix}-instance-state"
  description = "EC2 running/terminated events for the dev-box worker"
  event_pattern = jsonencode({
    source        = ["aws.ec2"]
    "detail-type" = ["EC2 Instance State-change Notification"]
    detail        = { state = ["running", "terminated"] }
  })

  tags = local.tags
}

resource "aws_cloudwatch_event_target" "instance_state" {
  rule = aws_cloudwatch_event_rule.instance_state.name
  arn  = aws_lambda_function.worker.arn
}

resource "aws_lambda_permission" "events" {
  statement_id  = "AllowEc2StateEvents"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.worker.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.instance_state.arn
}

# --- the tick -----------------------------------------------------------------------

resource "aws_scheduler_schedule" "tick" {
  name                = "${local.name_prefix}-tick"
  description         = "Dev-box idle, lifetime, readiness and cleanup checks"
  schedule_expression = local.tick_expression

  flexible_time_window {
    mode = "OFF"
  }

  target {
    arn      = aws_lambda_function.worker.arn
    role_arn = aws_iam_role.scheduler.arn
    input    = jsonencode({ kind = "tick" })

    retry_policy {
      maximum_retry_attempts = 0
    }
  }
}
