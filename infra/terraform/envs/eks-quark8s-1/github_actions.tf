# This role grants the external image build workflow temporary ECR access through GitHub Actions OIDC.
# This repository's workflows publish to GHCR.
# The token.actions.githubusercontent.com provider already exists in the account (not created by this repo; other
# repos may use it), so it is looked up, not managed.

variable "github_owner" {
  type        = string
  description = "GitHub user or organization login embedded in the image-build OIDC subject. Set in eks-quark8s-1.local.auto.tfvars."
}

variable "github_owner_id" {
  type        = string
  description = "That owner's numeric ID (repository_owner_id). Set in eks-quark8s-1.local.auto.tfvars."
}

variable "github_repo_name" {
  type        = string
  description = "Name of the repo trusted to push workspace images. Set in eks-quark8s-1.local.auto.tfvars."
}

variable "github_repo_id" {
  type        = string
  description = "That repo's numeric ID (repository_id). Set in eks-quark8s-1.local.auto.tfvars."
}

data "aws_iam_openid_connect_provider" "github" {
  url = "https://token.actions.githubusercontent.com"
}

data "aws_iam_policy_document" "github_images_trust" {
  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]
    principals {
      type        = "Federated"
      identifiers = [data.aws_iam_openid_connect_provider.github.arn]
    }
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:aud"
      values   = ["sts.amazonaws.com"]
    }
    # Trust branch workflows from the designated image repository, including manual runs from feature branches.
    # The repo uses GitHub's immutable OIDC subject (owner@id/repo@id), so a renamed or re-created repo can't match.
    # `gh api repos/OWNER/REPO --jq '{owner:.owner.login, owner_id:.owner.id, repo:.name, repo_id:.id}'` prints them.
    condition {
      test     = "StringLike"
      variable = "token.actions.githubusercontent.com:sub"
      values   = ["repo:${var.github_owner}@${var.github_owner_id}/${var.github_repo_name}@${var.github_repo_id}:ref:refs/heads/*"]
    }
  }
}

resource "aws_iam_role" "github_images" {
  name                 = "${var.cluster_name}-github-images"
  assume_role_policy   = data.aws_iam_policy_document.github_images_trust.json
  max_session_duration = 7200 # base build + smoke test + push
}

data "aws_iam_policy_document" "github_images" {
  statement {
    sid       = "EcrLogin"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }
  statement {
    sid = "PushWorkspaceImages"
    actions = [
      "ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:CompleteLayerUpload", "ecr:DescribeImages",
      "ecr:GetDownloadUrlForLayer", "ecr:InitiateLayerUpload", "ecr:PutImage", "ecr:UploadLayerPart",
    ]
    resources = [for k, r in aws_ecr_repository.this : r.arn if startswith(k, "workspace/")]
  }
}

resource "aws_iam_role_policy" "github_images" {
  role   = aws_iam_role.github_images.id
  policy = data.aws_iam_policy_document.github_images.json
}

output "github_images_role_arn" {
  value = aws_iam_role.github_images.arn
}
