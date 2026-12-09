# The only way in to the EKS API, which has no public endpoint (main.tf): operators tunnel through this instance with SSM
# Session Manager (scripts/eks_tunnel.py). It has no public IP, no inbound rule and no SSH key. IAM decides who may start
# a session and CloudTrail records each one; the EKS API then authenticates the caller again. It holds no data, so
# Terraform replaces it whenever Amazon Linux publishes a newer image.

data "aws_ssm_parameter" "bastion_ami" {
  name = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64"
}

resource "aws_security_group" "bastion" {
  name        = "${var.cluster_name}-bastion"
  description = "SSM tunnel to the EKS API. No inbound rules."
  vpc_id      = module.vpc.vpc_id
}

# The EKS API (private) and the SSM service (public, through the NAT). Nothing else in the VPC admits this group.
resource "aws_vpc_security_group_egress_rule" "bastion_https" {
  security_group_id = aws_security_group.bastion.id
  description       = "HTTPS to the EKS API and SSM"
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
  cidr_ipv4         = "0.0.0.0/0"
}

data "aws_iam_policy_document" "bastion_trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

# Only what Session Manager needs. The managed AmazonSSMManagedInstanceCore would also read every SSM parameter.
data "aws_iam_policy_document" "bastion" {
  statement {
    actions = [
      "ssm:UpdateInstanceInformation",
      "ssmmessages:CreateControlChannel",
      "ssmmessages:CreateDataChannel",
      "ssmmessages:OpenControlChannel",
      "ssmmessages:OpenDataChannel",
    ]
    resources = ["*"] # these actions don't support resource-level permissions
  }
}

resource "aws_iam_role" "bastion" {
  name               = "${var.cluster_name}-bastion"
  assume_role_policy = data.aws_iam_policy_document.bastion_trust.json
}

resource "aws_iam_role_policy" "bastion" {
  name   = "session-manager"
  role   = aws_iam_role.bastion.name
  policy = data.aws_iam_policy_document.bastion.json
}

resource "aws_iam_instance_profile" "bastion" {
  name = "${var.cluster_name}-bastion"
  role = aws_iam_role.bastion.name
}

resource "aws_instance" "bastion" {
  count = var.hibernate ? 0 : 1

  ami                         = data.aws_ssm_parameter.bastion_ami.insecure_value
  instance_type               = "t4g.nano"
  subnet_id                   = module.vpc.private_subnets[0]
  vpc_security_group_ids      = [aws_security_group.bastion.id]
  iam_instance_profile        = aws_iam_instance_profile.bastion.name
  associate_public_ip_address = false

  metadata_options {
    http_endpoint               = local.imds_locked.http_endpoint
    http_tokens                 = local.imds_locked.http_tokens
    http_put_response_hop_limit = local.imds_locked.http_put_response_hop_limit
  }

  root_block_device {
    encrypted = true
  }

  tags = { Name = "${var.cluster_name}-bastion" } # scripts/eks_tunnel.py finds it by this

  # The SSM agent registers at boot, so it needs the NAT route and its permissions by then.
  depends_on = [module.vpc, aws_iam_role_policy.bastion, aws_vpc_security_group_egress_rule.bastion_https]
}
