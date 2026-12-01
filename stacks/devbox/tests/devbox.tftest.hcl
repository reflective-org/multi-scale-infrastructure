# Devbox stack tests: plan-only against a fully mocked AWS provider. No run
# here ever touches a real AWS account. (The archive provider is real: it zips
# lambda/src into .build/ at plan time, which is local and harmless.)

mock_provider "aws" {
  override_data {
    target = data.aws_caller_identity.current
    values = { account_id = "123456789012" }
  }

  override_data {
    target = data.aws_ssm_parameter.dlami
    values = { value = "ami-0123456789abcdef0" }
  }

  # Fixed identifiers, so policy JSON and environment values are known at
  # plan time and can be asserted exactly.
  override_resource {
    target = aws_lambda_function.worker
    values = {
      arn = "arn:aws:lambda:us-east-2:123456789012:function:multi-scale-devbox-worker"
    }
  }
  override_resource {
    target = aws_launch_template.box
    values = {
      id  = "lt-0123456789abcdef0"
      arn = "arn:aws:ec2:us-east-2:123456789012:launch-template/lt-0123456789abcdef0"
    }
  }
  override_resource {
    target = aws_secretsmanager_secret.slack
    values = { arn = "arn:aws:secretsmanager:us-east-2:123456789012:secret:multi-scale-devbox/slack-AbCdEf" }
  }
  override_resource {
    target = aws_iam_role.box
    values = { arn = "arn:aws:iam::123456789012:role/multi-scale-devbox-box-1" }
  }
  override_resource {
    target = aws_iam_role.dlm
    values = { arn = "arn:aws:iam::123456789012:role/multi-scale-devbox-dlm-1" }
  }
  override_resource {
    target = aws_iam_role.ingress
    values = { arn = "arn:aws:iam::123456789012:role/multi-scale-devbox-ingress-1" }
  }
  override_resource {
    target = aws_iam_role.worker
    values = { arn = "arn:aws:iam::123456789012:role/multi-scale-devbox-worker-1" }
  }
  override_resource {
    target = aws_iam_role.scheduler
    values = { arn = "arn:aws:iam::123456789012:role/multi-scale-devbox-tick-1" }
  }
  override_resource {
    target = aws_dynamodb_table.sessions
    values = { arn = "arn:aws:dynamodb:us-east-2:123456789012:table/multi-scale-devbox-sessions" }
  }
  override_resource {
    target = aws_cloudwatch_log_group.ingress
    values = { arn = "arn:aws:logs:us-east-2:123456789012:log-group:/aws/lambda/multi-scale-devbox-ingress" }
  }
  override_resource {
    target = aws_cloudwatch_log_group.worker
    values = { arn = "arn:aws:logs:us-east-2:123456789012:log-group:/aws/lambda/multi-scale-devbox-worker" }
  }
  override_resource {
    target = aws_subnet.public
    values = {
      id  = "subnet-0123456789abcdef0"
      arn = "arn:aws:ec2:us-east-2:123456789012:subnet/subnet-0123456789abcdef0"
    }
  }
  override_resource {
    target = aws_security_group.box
    values = {
      id  = "sg-0123456789abcdef0"
      arn = "arn:aws:ec2:us-east-2:123456789012:security-group/sg-0123456789abcdef0"
    }
  }
  override_resource {
    target = aws_iam_instance_profile.box
    values = {
      name = "multi-scale-devbox-box-1"
      arn  = "arn:aws:iam::123456789012:instance-profile/multi-scale-devbox-box-1"
    }
  }
  override_resource {
    target = aws_cloudwatch_event_rule.instance_state
    values = { arn = "arn:aws:events:us-east-2:123456789012:rule/multi-scale-devbox-instance-state" }
  }
}

variables {
  slack_team_id = "T0TEAM123"
  slack_app_id  = "A0APP4567"
  scientists = {
    alice = {
      uid                 = 2001
      slack_user_id       = "U0ALICE01"
      home_volume_gib     = 1000
      preferred_az_suffix = "b"
      ssh_public_key      = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAlicePublicKeyForTests alice@laptop"
    }
    root_admin = {
      uid                 = 2002
      slack_user_id       = "U0ADMIN01"
      home_volume_gib     = 200
      preferred_az_suffix = "a"
      ssh_public_key      = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAdminPublicKeyForTests"
      admin               = true
    }
  }
}

# --- network --------------------------------------------------------------------

run "network_has_a_public_subnet_per_zone_and_no_inbound" {
  command = plan

  assert {
    condition     = toset(keys(aws_subnet.public)) == toset(["us-east-2a", "us-east-2b", "us-east-2c"])
    error_message = "The default subnet_azs should give one subnet in each of us-east-2a, b and c."
  }

  assert {
    condition     = alltrue([for s in aws_subnet.public : s.map_public_ip_on_launch])
    error_message = "Boxes need a public IP for egress (there is no NAT gateway)."
  }

  assert {
    condition     = aws_vpc_endpoint.s3.service_name == "com.amazonaws.us-east-2.s3" && aws_vpc_endpoint.s3.vpc_endpoint_type == "Gateway"
    error_message = "The canned-data copy should go through an S3 gateway endpoint."
  }

  assert {
    condition     = aws_vpc_security_group_egress_rule.all.ip_protocol == "-1"
    error_message = "The security group should allow all egress (and declare no ingress rules)."
  }
}

# --- registry, state, snapshots -----------------------------------------------------------

run "registry_has_one_plain_parameter_per_scientist" {
  command = plan

  assert {
    condition     = toset(keys(aws_ssm_parameter.scientist)) == toset(["alice", "root_admin"])
    error_message = "There should be one registry parameter per scientist."
  }

  assert {
    condition     = aws_ssm_parameter.scientist["alice"].type == "String" && aws_ssm_parameter.scientist["alice"].name == "/multi-scale-devbox/scientists/alice"
    error_message = "Registry entries are plain String parameters under /multi-scale-devbox/scientists."
  }

  assert {
    condition     = jsondecode(aws_ssm_parameter.scientist["alice"].value).uid == 2001 && jsondecode(aws_ssm_parameter.scientist["alice"].value).preferred_az == "us-east-2b" && jsondecode(aws_ssm_parameter.scientist["alice"].value).admin == false
    error_message = "A registry entry should carry the scientist's fields with the full preferred AZ."
  }

  assert {
    condition     = jsondecode(aws_ssm_parameter.scientist["root_admin"].value).admin == true
    error_message = "The admin flag should reach the registry."
  }

  assert {
    condition     = aws_dynamodb_table.sessions.point_in_time_recovery[0].enabled && aws_dynamodb_table.sessions.deletion_protection_enabled
    error_message = "The sessions table must have point-in-time recovery and deletion protection."
  }

  assert {
    condition     = aws_dlm_lifecycle_policy.home.policy_details[0].target_tags["devbox:home"] == "true"
    error_message = "Daily snapshots should target devbox:home = true volumes."
  }

  assert {
    condition     = aws_dlm_lifecycle_policy.home.policy_details[0].schedule[0].retain_rule[0].interval == 14 && aws_dlm_lifecycle_policy.home.policy_details[0].schedule[0].retain_rule[0].interval_unit == "DAYS"
    error_message = "Snapshot retention must be age-based (14 days by default), not count-based."
  }
}

run "no_scientists_is_valid" {
  command = plan

  variables {
    scientists = {}
  }

  assert {
    condition     = length(aws_ssm_parameter.scientist) == 0
    error_message = "A stack with no scientists should plan with no registry parameters."
  }
}

# --- launch template and boot script ------------------------------------------------------

run "launch_template_is_hardened_and_flexible" {
  command = plan

  assert {
    condition     = aws_launch_template.box.instance_initiated_shutdown_behavior == "terminate"
    error_message = "A box that shuts itself down must terminate, not sit stopped."
  }

  assert {
    condition     = aws_launch_template.box.metadata_options[0].http_tokens == "required" && aws_launch_template.box.metadata_options[0].instance_metadata_tags == "enabled" && aws_launch_template.box.metadata_options[0].http_put_response_hop_limit == 2
    error_message = "IMDSv2 only, tags in metadata (the boot script reads Owner), hop limit 2 for Docker."
  }

  assert {
    condition     = length(aws_launch_template.box.network_interfaces) == 0 && aws_launch_template.box.instance_type == null
    error_message = "The worker supplies the subnet and instance type per launch, so the template must not."
  }

  assert {
    condition     = aws_launch_template.box.block_device_mappings[0].ebs[0].encrypted == "true" && aws_launch_template.box.block_device_mappings[0].ebs[0].delete_on_termination == "true"
    error_message = "The root volume must be encrypted and deleted with the box."
  }

  assert {
    condition     = aws_launch_template.box.image_id == "ami-0123456789abcdef0" && aws_launch_template.box.update_default_version
    error_message = "With no ami_id, the template should pin the SSM-resolved Deep Learning AMI as its default version."
  }
}

run "user_data_is_static_and_holds_no_secrets" {
  command = plan

  assert {
    condition     = strcontains(base64decode(aws_launch_template.box.user_data), "REGISTRY_PATH=\"/multi-scale-devbox/scientists\"")
    error_message = "The boot script should look scientists up in the registry."
  }

  assert {
    condition     = !strcontains(base64decode(aws_launch_template.box.user_data), "ssh-ed25519") && !strcontains(base64decode(aws_launch_template.box.user_data), "U0ALICE01")
    error_message = "No registry values may be baked into user data; it is the same for every scientist."
  }

  assert {
    condition     = !can(regex("xox[bpas]-", base64decode(aws_launch_template.box.user_data)))
    error_message = "No Slack token may appear in user data."
  }

  assert {
    condition     = strcontains(base64decode(aws_launch_template.box.user_data), "IDLE_BUSY_CORES=\"1\"") && strcontains(base64decode(aws_launch_template.box.user_data), "BootComplete")
    error_message = "The metrics script and the BootComplete marker should be embedded."
  }

  assert {
    condition     = strcontains(base64decode(aws_launch_template.box.user_data), "CANNED_BUCKET=\"\"")
    error_message = "With no canned_data_bucket the copy is skipped."
  }
}

run "explicit_ami_skips_ssm" {
  command = plan

  variables {
    ami_id = "ami-0fedcba9876543210"
  }

  assert {
    condition     = length(data.aws_ssm_parameter.dlami) == 0 && aws_launch_template.box.image_id == "ami-0fedcba9876543210"
    error_message = "An explicit ami_id must bypass the SSM lookup."
  }
}

# --- instance role ----------------------------------------------------------------------------

run "instance_role_is_tiny" {
  command = plan

  assert {
    condition     = aws_iam_role_policy_attachment.box_ssm_core.policy_arn == "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
    error_message = "Boxes need the SSM core policy for Session Manager."
  }

  assert {
    condition     = toset(flatten([for s in jsondecode(aws_iam_role_policy.box.policy).Statement : s.Action if s.Effect == "Allow"])) == toset(["cloudwatch:PutMetricData", "ssm:GetParameter"])
    error_message = "Without canned data, the box role may only publish metrics and read the registry."
  }

  assert {
    condition     = one([for s in jsondecode(aws_iam_role_policy.box.policy).Statement : s.Condition.StringEquals["cloudwatch:namespace"] if s.Sid == "PublishOwnMetrics"]) == "MultiScale/Devbox"
    error_message = "PutMetricData must be limited to the MultiScale/Devbox namespace."
  }

  assert {
    condition     = one([for s in jsondecode(aws_iam_role_policy.box.policy).Statement : s.Resource if s.Sid == "ReadScientistRegistry"]) == "arn:aws:ssm:us-east-2:123456789012:parameter/multi-scale-devbox/scientists/*"
    error_message = "Registry reads must be scoped to the registry path, not *."
  }

  assert {
    condition     = one([for s in jsondecode(aws_iam_role_policy.box.policy).Statement : s.NotResource if s.Effect == "Deny"]) == "arn:aws:ssm:us-east-2:123456789012:parameter/multi-scale-devbox/scientists/*"
    error_message = "The role must deny parameter reads outside the registry (AmazonSSMManagedInstanceCore allows them all)."
  }
}

run "canned_data_adds_scoped_s3_read" {
  command = plan

  variables {
    canned_data_bucket = "multi-scale-canned"
    canned_data_prefix = "dev/v3/"
  }

  assert {
    condition     = one([for s in jsondecode(aws_iam_role_policy.box.policy).Statement : s.Resource if s.Sid == "ReadCannedData"]) == "arn:aws:s3:::multi-scale-canned/dev/v3/*"
    error_message = "Canned-data reads must be scoped to the bucket prefix."
  }

  assert {
    condition     = strcontains(base64decode(aws_launch_template.box.user_data), "CANNED_BUCKET=\"multi-scale-canned\"")
    error_message = "The boot script should copy from the configured bucket."
  }
}

# --- Lambdas and their wiring ------------------------------------------------------------

run "lambdas_and_triggers" {
  command = plan

  assert {
    condition     = aws_lambda_function.ingress.runtime == "python3.14" && aws_lambda_function.worker.architectures[0] == "arm64"
    error_message = "Both functions run Python 3.14 on arm64."
  }

  assert {
    condition     = aws_lambda_function_url.ingress.authorization_type == "NONE"
    error_message = "Slack can't sign AWS requests, so the Function URL has no AWS auth (Slack signatures are checked in code)."
  }

  assert {
    condition     = aws_lambda_permission.url_invoke_url.action == "lambda:InvokeFunctionUrl" && aws_lambda_permission.url_invoke_url.function_url_auth_type == "NONE"
    error_message = "A public Function URL needs the InvokeFunctionUrl permission."
  }

  assert {
    condition     = aws_lambda_permission.url_invoke_function.action == "lambda:InvokeFunction" && aws_lambda_permission.url_invoke_function.invoked_via_function_url
    error_message = "A public Function URL also needs InvokeFunction limited to invocations via the URL."
  }

  assert {
    condition     = aws_lambda_function_event_invoke_config.worker.maximum_retry_attempts == 0
    error_message = "The worker must never retry an async invocation (a replayed /gpu up would launch twice)."
  }

  assert {
    condition     = aws_lambda_permission.events.principal == "events.amazonaws.com" && aws_lambda_permission.events.source_arn == "arn:aws:events:us-east-2:123456789012:rule/multi-scale-devbox-instance-state"
    error_message = "EventBridge needs permission to invoke the worker, scoped to the instance-state rule."
  }

  assert {
    condition     = jsondecode(aws_cloudwatch_event_rule.instance_state.event_pattern).detail.state == ["running", "terminated"]
    error_message = "The worker needs running (attach) and terminated (close) events."
  }

  assert {
    condition     = aws_scheduler_schedule.tick.schedule_expression == "rate(2 minutes)" && jsondecode(aws_scheduler_schedule.tick.target[0].input).kind == "tick"
    error_message = "The tick runs every 2 minutes by default."
  }

  assert {
    condition     = aws_lambda_function.ingress.environment[0].variables.SECRET_ARN == "arn:aws:secretsmanager:us-east-2:123456789012:secret:multi-scale-devbox/slack-AbCdEf"
    error_message = "The Lambdas get the secret's ARN, never its value."
  }

  assert {
    condition = alltrue([
      for v in concat(values(aws_lambda_function.ingress.environment[0].variables), values(aws_lambda_function.worker.environment[0].variables)) :
      !can(regex("xox[bpas]-|[0-9a-f]{32}", v))
    ])
    error_message = "No environment variable may hold a Slack token or signing secret."
  }

  assert {
    condition     = jsondecode(aws_lambda_function.worker.environment[0].variables.SIZES).a100.instance_type == "p4d.24xlarge" && aws_lambda_function.worker.environment[0].variables.DEFAULT_SIZE == "a100"
    error_message = "The 8×A100 size is the default while the P quota is 128 vCPUs."
  }

  assert {
    condition     = aws_cloudwatch_log_group.worker.retention_in_days == 90
    error_message = "Log groups are created by the stack with retention."
  }
}

run "one_minute_tick_is_singular" {
  command = plan

  variables {
    tick_minutes = 1
  }

  assert {
    condition     = aws_scheduler_schedule.tick.schedule_expression == "rate(1 minute)"
    error_message = "EventBridge Scheduler needs the singular unit for 1."
  }
}

# --- Lambda IAM ------------------------------------------------------------------------------

run "ingress_role_is_minimal" {
  command = plan

  assert {
    condition = toset(flatten([for s in jsondecode(aws_iam_role_policy.ingress.policy).Statement : s.Action])) == toset([
      "lambda:InvokeFunction", "secretsmanager:GetSecretValue", "ssm:GetParametersByPath", "logs:CreateLogStream", "logs:PutLogEvents",
    ])
    error_message = "The internet-facing ingress role may only invoke the worker, read the secret and registry, and log."
  }

  assert {
    condition     = one([for s in jsondecode(aws_iam_role_policy.ingress.policy).Statement : s.Resource if s.Sid == "HandOffToWorker"]) == "arn:aws:lambda:us-east-2:123456789012:function:multi-scale-devbox-worker"
    error_message = "ingress may invoke only the worker."
  }
}

run "worker_role_is_tag_scoped" {
  command = plan

  assert {
    condition = alltrue([
      for s in jsondecode(aws_iam_role_policy.worker.policy).Statement :
      try(s.Condition.StringEquals["aws:ResourceTag/Stack"], "") == "devbox"
      if length(setintersection(toset(s.Action), toset(["ec2:TerminateInstances", "ec2:AttachVolume", "ec2:DeleteVolume", "ec2:DeleteSnapshot"]))) > 0
    ])
    error_message = "Every statement that can terminate, attach or delete must require Stack = devbox on the resource."
  }

  assert {
    condition     = toset(one([for s in jsondecode(aws_iam_role_policy.worker.policy).Statement : s.Condition.StringEquals["ec2:InstanceType"] if s.Sid == "LaunchInstance"])) == toset(["p4d.24xlarge", "p5.48xlarge", "p5.4xlarge", "g6e.4xlarge", "g6e.12xlarge"])
    error_message = "The worker may launch exactly the configured instance types."
  }

  assert {
    condition     = one([for s in jsondecode(aws_iam_role_policy.worker.policy).Statement : s.Condition.StringEquals["ec2:LaunchTemplate"] if s.Sid == "LaunchInstance"]) == "arn:aws:ec2:us-east-2:123456789012:launch-template/lt-0123456789abcdef0"
    error_message = "The worker may launch only from this stack's launch template."
  }

  assert {
    condition     = one([for s in jsondecode(aws_iam_role_policy.worker.policy).Statement : s.Condition.StringEquals["aws:ResourceTag/devbox:allowed"] if s.Sid == "LaunchIntoOpenedBlocks"]) == "true"
    error_message = "Capacity blocks must be opened to dev boxes by tag."
  }

  assert {
    condition     = one([for s in jsondecode(aws_iam_role_policy.worker.policy).Statement : s.Condition.Bool["ec2:Encrypted"] if s.Sid == "CreateEncryptedHomeVolumes"]) == "true"
    error_message = "Home volumes must be created encrypted."
  }

  assert {
    condition     = toset(one([for s in jsondecode(aws_iam_role_policy.worker.policy).Statement : s.Condition["ForAllValues:StringEquals"]["aws:TagKeys"] if s.Sid == "RetagHomeVolumes"])) == toset(["devbox:superseded-at", "devbox:home"])
    error_message = "Retagging existing volumes is limited to the zone-move tags."
  }

  assert {
    condition = one([
      for s in jsondecode(aws_iam_role_policy.worker.policy).Statement : s
      if s.Sid == "PassBoxRole"
    ]).Resource == "arn:aws:iam::123456789012:role/multi-scale-devbox-box-1"
    error_message = "iam:PassRole must name only the box role."
  }

  assert {
    condition     = !contains(flatten([for s in jsondecode(aws_iam_role_policy.worker.policy).Statement : s.Action]), "ec2:CreateCapacityReservation") && !contains(flatten([for s in jsondecode(aws_iam_role_policy.worker.policy).Statement : s.Action]), "ec2:PurchaseCapacityBlock")
    error_message = "The service never buys capacity."
  }
}

# --- scientist access ------------------------------------------------------------------------

run "scientists_reach_only_their_own_box" {
  command = plan

  assert {
    condition     = one([for s in jsondecode(aws_iam_policy.scientist.policy).Statement : s.Condition.StringEquals["ssm:resourceTag/Owner"] if s.Sid == "SshToOwnBox"]) == "$${aws:PrincipalTag/devbox-user}"
    error_message = "StartSession must require Owner = the caller's devbox-user principal tag."
  }

  assert {
    condition     = [for a in flatten([for s in jsondecode(aws_iam_policy.scientist.policy).Statement : s.Action]) : a if startswith(a, "ec2")] == ["ec2:DescribeInstances"]
    error_message = "Scientists get no EC2 action beyond DescribeInstances (and no Instance Connect)."
  }

  assert {
    condition     = one([for s in jsondecode(aws_iam_policy.scientist.policy).Statement : s.Resource if s.Sid == "SshDocument"]) == "arn:aws:ssm:us-east-2::document/AWS-StartSSHSession"
    error_message = "Scientists may start only the SSH session document."
  }
}

run "probe_args_point_at_the_stack" {
  command = plan

  assert {
    condition     = strcontains(output.probe_args, "--subnets us-east-2a=subnet-0123456789abcdef0,") && strcontains(output.probe_args, "--instance-profile multi-scale-devbox-box-1")
    error_message = "probe_args should hand the probe this stack's subnets and instance profile."
  }
}

# --- input validation --------------------------------------------------------------------------

run "duplicate_uids_are_rejected" {
  command = plan
  variables {
    scientists = {
      a = { uid = 2001, slack_user_id = "U0A", home_volume_gib = 100, preferred_az_suffix = "a", ssh_public_key = "ssh-ed25519 AAAA" }
      b = { uid = 2001, slack_user_id = "U0B", home_volume_gib = 100, preferred_az_suffix = "a", ssh_public_key = "ssh-ed25519 AAAA" }
    }
  }
  expect_failures = [var.scientists]
}

run "bad_username_is_rejected" {
  command = plan
  variables {
    scientists = {
      "Alice!" = { uid = 2001, slack_user_id = "U0A", home_volume_gib = 100, preferred_az_suffix = "a", ssh_public_key = "ssh-ed25519 AAAA" }
    }
  }
  expect_failures = [var.scientists]
}

run "preferred_az_outside_subnets_is_rejected" {
  command = plan
  variables {
    scientists = {
      alice = { uid = 2001, slack_user_id = "U0A", home_volume_gib = 100, preferred_az_suffix = "z", ssh_public_key = "ssh-ed25519 AAAA" }
    }
  }
  expect_failures = [var.scientists]
}

run "bad_public_key_is_rejected" {
  command = plan
  variables {
    scientists = {
      alice = { uid = 2001, slack_user_id = "U0A", home_volume_gib = 100, preferred_az_suffix = "a", ssh_public_key = "not-a-key" }
    }
  }
  expect_failures = [var.scientists]
}

run "default_size_must_exist" {
  command = plan
  variables {
    default_size = "a10"
  }
  expect_failures = [var.default_size]
}

run "size_cannot_shadow_a_command" {
  command = plan
  variables {
    sizes = {
      block = { instance_type = "p5.48xlarge", gpus = "8×H100", hourly_usd = 55.04 }
    }
    default_size = "block"
  }
  expect_failures = [var.sizes]
}

run "slack_ids_are_validated" {
  command = plan
  variables {
    slack_team_id = "not-a-team-id"
  }
  expect_failures = [var.slack_team_id]
}

run "tag_keys_must_suit_instance_metadata" {
  command = plan
  variables {
    tags = { "Cost Center" = "science" }
  }
  expect_failures = [var.tags]
}

run "canned_prefix_must_be_plain" {
  command = plan
  variables {
    canned_data_bucket = "multi-scale-canned"
    canned_data_prefix = "/abs"
  }
  expect_failures = [var.canned_data_prefix]
}
