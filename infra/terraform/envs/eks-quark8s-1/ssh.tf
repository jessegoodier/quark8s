# SSH gateway (services/workspace-gateway/ssh_gateway.go, k8s/platform/ssh-gateway). It faces outside, so it only reads the
# users table items it decides with: the user, their extra workspaces and the per-group switches. The encrypted tokens on
# USER# items stay unreadable to it: it has no KMS access.
resource "aws_iam_role" "ssh_gateway" {
  name               = "${var.cluster_name}-ssh-gateway"
  assume_role_policy = data.aws_iam_policy_document.pod_identity_trust.json
}

resource "aws_eks_pod_identity_association" "ssh_gateway" {
  count           = var.hibernate ? 0 : 1
  cluster_name    = module.eks[0].cluster_name
  namespace       = "agent-system"
  service_account = "ssh-gateway"
  role_arn        = aws_iam_role.ssh_gateway.arn
}

data "aws_iam_policy_document" "ssh_gateway" {
  statement {
    sid       = "ReadUsersAndSSHPolicy"
    actions   = ["dynamodb:GetItem"]
    resources = [aws_dynamodb_table.finops["users"].arn]
    condition {
      test     = "ForAllValues:StringLike"
      variable = "dynamodb:LeadingKeys"
      values   = ["USER#*", "WS#*", "META#ssh"]
    }
  }
}

resource "aws_iam_role_policy" "ssh_gateway" {
  name   = "read-users"
  role   = aws_iam_role.ssh_gateway.name
  policy = data.aws_iam_policy_document.ssh_gateway.json
}
