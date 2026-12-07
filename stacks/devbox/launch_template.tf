# The launch template every session starts from. It carries no instance type
# and no subnet: the worker supplies both per launch (the size the scientist
# asked for, in the zone of their home volume).

# The AL2023 Deep Learning Base GPU AMI (NVIDIA driver, CUDA, Docker with the
# NVIDIA toolkit; supports p4d, p5, g5, g6 and g6e), resolved once per apply and pinned
# into the template, so a moving "latest" pointer can't change the GPU driver
# under a scientist's environments between sessions. Copy resolved_ami_id
# into ami_id after the first apply to make driver bumps deliberate.
data "aws_ssm_parameter" "dlami" {
  count = var.ami_id == null ? 1 : 0

  name = "/aws/service/deeplearning/ami/x86_64/base-oss-nvidia-driver-gpu-amazon-linux-2023/latest/ami-id"
}

locals {
  # An AMI ID is not a secret; unmark it to keep plan output legible.
  ami_id = var.ami_id != null ? var.ami_id : nonsensitive(one(data.aws_ssm_parameter.dlami[*].value))

  metrics_script = templatefile("${path.module}/templates/devbox-metrics.sh.tpl", {
    region                 = var.region
    metric_namespace       = local.metric_namespace
    idle_gpu_threshold_pct = var.idle_gpu_threshold_pct
    idle_busy_cores        = var.idle_busy_cores
    idle_network_mbps      = var.idle_network_mbps
    idle_minutes           = var.idle_minutes
    idle_grace_minutes     = var.idle_grace_minutes
  })

  # Static: identical for every scientist and session. No registry values and
  # nothing secret (user data is readable by anyone who can describe the
  # instance, and from the box itself).
  user_data = templatefile("${path.module}/templates/user_data.sh.tpl", {
    region             = var.region
    registry_path      = local.registry_path
    metric_namespace   = local.metric_namespace
    canned_data_bucket = var.canned_data_bucket == null ? "" : var.canned_data_bucket
    canned_data_prefix = var.canned_data_prefix
    metrics_script     = local.metrics_script
  })
}

resource "aws_launch_template" "box" {
  name_prefix = "${local.name_prefix}-"
  description = "On-demand GPU dev box (stacks/devbox)"

  image_id               = local.ami_id
  vpc_security_group_ids = [aws_security_group.box.id]

  iam_instance_profile {
    arn = aws_iam_instance_profile.box.arn
  }

  # `shutdown` on the box terminates it: the boot script's failure path and
  # anyone's `sudo poweroff` both end billing instead of leaving a stopped box.
  instance_initiated_shutdown_behavior = "terminate"

  # IMDSv2 only. Hop limit 2 so Docker containers on the box can reach
  # metadata (the role is tiny; iam_instance.tf). Instance tags in metadata
  # are how the static boot script learns its owner and home volume.
  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 2
    instance_metadata_tags      = "enabled"
  }

  block_device_mappings {
    device_name = "/dev/xvda"

    ebs {
      volume_type           = "gp3"
      volume_size           = var.root_volume_size_gib
      encrypted             = true
      delete_on_termination = true
    }
  }

  user_data = base64encode(local.user_data)

  tag_specifications {
    resource_type = "instance"
    tags          = merge(local.tags, { Name = "${local.name_prefix}-session" })
  }

  tag_specifications {
    resource_type = "volume"
    tags          = merge(local.tags, { Name = "${local.name_prefix}-root" })
  }

  tag_specifications {
    resource_type = "network-interface"
    tags          = local.tags
  }

  # The worker launches $Default, so each apply's template is what the next
  # session gets. Running sessions are untouched.
  update_default_version = true

  tags = local.tags
}
