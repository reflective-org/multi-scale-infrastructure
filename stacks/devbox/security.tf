# No inbound rules at all. Scientists reach their box through an SSM Session
# Manager tunnel (VS Code Remote-SSH with an AWS-StartSSHSession ProxyCommand),
# which the SSM agent opens outbound over HTTPS; nothing on the internet can
# reach these machines. This differs from the capacity-block runtime stack,
# which admits SSH from admin CIDRs: Session Manager works from any network
# with the scientist's own AWS identity and has no one-hour connection cap.

resource "aws_security_group" "box" {
  name_prefix = "${local.name_prefix}-"
  description = "Dev boxes: no inbound; all outbound"
  vpc_id      = aws_vpc.this.id

  tags = merge(local.tags, { Name = local.name_prefix })

  lifecycle {
    create_before_destroy = true
  }
}

# Egress: everything. Scientists install from PyPI, conda channels, GitHub,
# container registries and Hugging Face, on ports that aren't all 443, behind
# CDN ranges that can't be listed. The boxes hold no secrets beyond a small
# instance role (iam_instance.tf).
#trivy:ignore:AVD-AWS-0104
resource "aws_vpc_security_group_egress_rule" "all" {
  security_group_id = aws_security_group.box.id
  description       = "All outbound"
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "-1"

  tags = local.tags
}
