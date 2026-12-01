output "slack_request_url" {
  description = "Paste into the Slack app as the slash command's Request URL and as the Interactivity Request URL (slack-app-manifest.yaml)."
  value       = aws_lambda_function_url.ingress.function_url
}

output "slack_secret_arn" {
  description = "Secrets Manager secret the Lambdas read. Its value is set out of band; see put_slack_secret_command."
  value       = aws_secretsmanager_secret.slack.arn
}

output "put_slack_secret_command" {
  description = "Sets the Slack credentials. Run it yourself with the values from the Slack app page; never commit them."
  value       = "read -rs SIGNING && read -rs BOT && aws secretsmanager put-secret-value --region ${var.region} --secret-id ${aws_secretsmanager_secret.slack.arn} --secret-string \"{\\\"signing_secret\\\":\\\"$SIGNING\\\",\\\"bot_token\\\":\\\"$BOT\\\"}\"; unset SIGNING BOT"
}

output "scientist_policy_arn" {
  description = "Attach to each scientist's AWS identity, with the principal tag devbox-user = <username>."
  value       = aws_iam_policy.scientist.arn
}

output "resolved_ami_id" {
  description = "AMI the launch template uses. Copy it into ami_id so later applies don't move every box to a new GPU driver."
  value       = local.ami_id
}

output "launch_template_id" {
  description = "Launch template every session starts from."
  value       = aws_launch_template.box.id
}

output "subnet_ids_by_az" {
  description = "Dev-box subnet per AZ."
  value       = { for az, s in aws_subnet.public : az => s.id }
}

output "security_group_id" {
  description = "Dev-box security group (no inbound rules)."
  value       = aws_security_group.box.id
}

output "instance_profile_name" {
  description = "Instance profile of the boxes (SSM, metrics, registry). The capacity probe's reachable mode uses it."
  value       = aws_iam_instance_profile.box.name
}

output "sessions_table" {
  description = "DynamoDB table holding session state and each scientist's canonical home volume."
  value       = aws_dynamodb_table.sessions.name
}

output "probe_args" {
  description = "Flags pointing scripts/capacity-probe.sh at this stack's network."
  value       = "--region ${var.region} --subnets ${join(",", [for az, s in aws_subnet.public : "${az}=${s.id}"])} --security-group ${aws_security_group.box.id} --instance-profile ${aws_iam_instance_profile.box.name}"
}
