# Optional AWS model invocation. The workspace and metering tables use the in-cluster endpoint.
locals {
  bedrock_profiles_enabled = var.bedrock_enabled
  finops_namespace         = "agent-system"
  finops_service_account   = "bedrock-finops-proxy"
  prompt_log_bucket        = "${var.cluster_name}-prompt-logs-${local.account_id}"
}

# Prompt and response bodies for our users only (account-wide Bedrock invocation logging stays off).
resource "aws_s3_bucket" "prompt_logs" {
  count = var.bedrock_prompt_logs ? 1 : 0

  bucket = local.prompt_log_bucket

}

resource "aws_s3_bucket_ownership_controls" "prompt_logs" {
  count = var.bedrock_prompt_logs ? 1 : 0

  bucket = aws_s3_bucket.prompt_logs[0].id
  rule { object_ownership = "BucketOwnerEnforced" }
}

resource "aws_s3_bucket_public_access_block" "prompt_logs" {
  count = var.bedrock_prompt_logs ? 1 : 0

  bucket                  = aws_s3_bucket.prompt_logs[0].id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "prompt_logs" {
  count = var.bedrock_prompt_logs ? 1 : 0

  bucket = aws_s3_bucket.prompt_logs[0].id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

# Unversioned on purpose, so the 90-day expiration really deletes the prompts.
resource "aws_s3_bucket_lifecycle_configuration" "prompt_logs" {
  count = var.bedrock_prompt_logs ? 1 : 0

  bucket = aws_s3_bucket.prompt_logs[0].id
  rule {
    id     = "expire-90d"
    status = "Enabled"
    filter {}
    expiration { days = 90 }
    abort_incomplete_multipart_upload { days_after_initiation = 1 }
  }
}

data "aws_iam_policy_document" "prompt_logs_tls_only" {
  count = var.bedrock_prompt_logs ? 1 : 0

  statement {
    sid       = "DenyInsecureTransport"
    effect    = "Deny"
    actions   = ["s3:*"]
    resources = [aws_s3_bucket.prompt_logs[0].arn, "${aws_s3_bucket.prompt_logs[0].arn}/*"]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

resource "aws_s3_bucket_policy" "prompt_logs" {
  count = var.bedrock_prompt_logs ? 1 : 0

  bucket     = aws_s3_bucket.prompt_logs[0].id
  policy     = data.aws_iam_policy_document.prompt_logs_tls_only[0].json
  depends_on = [aws_s3_bucket_public_access_block.prompt_logs]
}

resource "aws_iam_role" "finops_proxy" {
  count = var.bedrock_enabled ? 1 : 0

  name               = "${var.cluster_name}-bedrock-finops-proxy"
  assume_role_policy = data.aws_iam_policy_document.pod_identity_trust.json
}

resource "aws_eks_pod_identity_association" "finops_proxy" {
  count = var.bedrock_enabled ? 1 : 0

  cluster_name    = module.eks[0].cluster_name
  namespace       = local.finops_namespace
  service_account = local.finops_service_account
  role_arn        = aws_iam_role.finops_proxy[0].arn
}

# The proxy signs each Bedrock call as a per-user session of this role (session name and tag user-id=<id>), so CUR 2.0
# attributes cost by caller (line_item_iam_principal, iamPrincipal/user-id). Only the proxy role may assume it, and
# only with the tag set.
data "aws_iam_policy_document" "bedrock_invoker_trust" {
  count = var.bedrock_enabled ? 1 : 0

  statement {
    actions = ["sts:AssumeRole", "sts:TagSession"]
    principals {
      type        = "AWS"
      identifiers = [aws_iam_role.finops_proxy[0].arn]
    }
    condition {
      test     = "Null"
      variable = "aws:RequestTag/user-id"
      values   = ["false"]
    }
  }
}

resource "aws_iam_role" "bedrock_invoker" {
  count = var.bedrock_enabled ? 1 : 0

  name                 = "${var.cluster_name}-bedrock-invoker"
  assume_role_policy   = data.aws_iam_policy_document.bedrock_invoker_trust[0].json
  max_session_duration = 3600
}

data "aws_iam_policy_document" "bedrock_invoker" {
  count = var.bedrock_enabled ? 1 : 0

  statement {
    sid       = "InvokeViaApplicationProfiles"
    actions   = ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream", "bedrock:CountTokens"]
    resources = values(local.bedrock_app_profiles)
  }
  statement {
    sid       = "RoutedFoundationModels"
    actions   = ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream", "bedrock:CountTokens"]
    resources = local.bedrock_model_arns
    condition {
      test     = "StringEquals"
      variable = "bedrock:InferenceProfileArn"
      values   = values(local.bedrock_app_profiles)
    }
  }
}

resource "aws_iam_role_policy" "bedrock_invoker" {
  count = var.bedrock_enabled ? 1 : 0

  name   = "bedrock-via-application-profiles"
  role   = aws_iam_role.bedrock_invoker[0].name
  policy = data.aws_iam_policy_document.bedrock_invoker[0].json

  lifecycle {
    precondition {
      condition     = alltrue([for a in values(local.bedrock_app_profiles) : a != null])
      error_message = "Missing Bedrock application inference profile(s); run scripts/aws-create-inference-profiles.py (AGENTS.md)."
    }
  }
}

data "aws_iam_policy_document" "finops_proxy" {
  count = var.bedrock_enabled ? 1 : 0

  statement {
    sid       = "AssumeInvokerPerUser"
    actions   = ["sts:AssumeRole", "sts:TagSession"]
    resources = [aws_iam_role.bedrock_invoker[0].arn]
  }
  dynamic "statement" {
    for_each = aws_s3_bucket.prompt_logs
    content {
      sid       = "WritePromptLogs"
      actions   = ["s3:PutObject"]
      resources = ["${statement.value.arn}/prompts/*"]
    }
  }
}

resource "aws_iam_role_policy" "finops_proxy" {
  count = var.bedrock_enabled ? 1 : 0

  name   = "bedrock-promptlogs"
  role   = aws_iam_role.finops_proxy[0].name
  policy = data.aws_iam_policy_document.finops_proxy[0].json
}

output "finops_prompt_log_bucket" {
  value = one(aws_s3_bucket.prompt_logs[*].bucket)
}

# Proxy MODEL_PROFILES: {"claude-sonnet-5-5": "<application inference profile ARN>", ...}
output "bedrock_model_profiles" {
  value = local.bedrock_app_profiles
}

output "finops_proxy_role_arn" {
  value = one(aws_iam_role.finops_proxy[*].arn)
}

# Proxy BEDROCK_INVOKER_ROLE_ARN
output "bedrock_invoker_role_arn" {
  value = one(aws_iam_role.bedrock_invoker[*].arn)
}
