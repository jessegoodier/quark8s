# GitHub App user tokens (docs/github-app.md). workspace-gateway's /github/callback stores each user's
# access + refresh token in the users table (finops.tf), encrypted with the key below; github-credential-provider
# decrypts them for atenet-egress and writes refreshed pairs back. The ECR repo platform/github-credential-provider
# is in ecr.tf. The app secret agent-platform/github-app was created by scripts/github_app_setup.py (not Terraform).
locals {
  github_namespace = "agent-system"
  # Every Encrypt/Decrypt must carry one of these purposes (plus "user"); the IAM conditions below require it.
  github_token_purpose = "github-user-token"
  # Per-user Bob API keys (services/workspace-gateway/bob.go), sealed with the same key.
  bob_key_purpose = "bob-api-key"
  # Per-user Kiro API keys (services/workspace-gateway/kiro.go), sealed with the same key.
  kiro_key_purpose = "kiro-api-key"
  # Per-user OpenRouter API keys (services/workspace-gateway/openrouter.go), sealed with the same key.
  openrouter_key_purpose = "openrouter-api-key"
  # Per-user Anthropic API keys (services/workspace-gateway/anthropic.go), sealed with the same key.
  anthropic_key_purpose = "anthropic-api-key"
  # Per-user OpenAI API keys (services/workspace-gateway/openai.go), sealed with the same key.
  openai_key_purpose = "openai-api-key"
  # Per-user manual SSH authorized_keys (services/workspace-gateway/ssh_keys.go), sealed with the same key.
  ssh_keys_purpose = "ssh-authorized-keys"
}

data "aws_secretsmanager_secret" "github_app" {
  name = "agent-platform/github-app" # aws/secretsmanager default key: no KMS grant needed to read it
}

# Dedicated key so only these two roles (and the account admins) can ever decrypt user tokens and Bob/Kiro API keys.
resource "aws_kms_key" "github_tokens" {
  description             = "${var.cluster_name}: GitHub App user tokens in the users table"
  enable_key_rotation     = true
  deletion_window_in_days = 30
  # No explicit policy: the default grants the account root, so the IAM policies below authorize use.

  # Losing this key makes every stored GitHub token and Bob API key unreadable.
  lifecycle { prevent_destroy = true }
}

resource "aws_kms_alias" "github_tokens" {
  name          = "alias/${var.cluster_name}-github-tokens"
  target_key_id = aws_kms_key.github_tokens.key_id
}

resource "aws_iam_role" "github" {
  for_each           = toset(["workspace-gateway", "github-credential-provider"])
  name               = "${var.cluster_name}-${each.key}"
  assume_role_policy = data.aws_iam_policy_document.pod_identity_trust.json
}

resource "aws_eks_pod_identity_association" "github" {
  for_each        = { for k, r in aws_iam_role.github : k => r if !var.hibernate }
  cluster_name    = module.eks[0].cluster_name
  namespace       = local.github_namespace
  service_account = each.key
  role_arn        = each.value.arn
}

# workspace-gateway: read the OAuth client, encrypt a new token pair, write the user's GitHub attributes; workspace registry.
data "aws_iam_policy_document" "github_gateway" {
  statement {
    sid       = "ReadGitHubApp"
    actions   = ["secretsmanager:GetSecretValue"]
    resources = [data.aws_secretsmanager_secret.github_app.arn]
  }
  statement {
    sid       = "WriteUserTokens"
    actions   = ["dynamodb:UpdateItem"]
    resources = [aws_dynamodb_table.finops["users"].arn]
  }
  # Self-service workspaces (services/workspace-gateway/provision.go): EMAIL#/USER#/META# items, request log. The idle
  # controller (idle.go) writes idle_* on USER# and its lease META#idle-leader with the same actions.
  statement {
    sid       = "WorkspaceRegistry"
    actions   = ["dynamodb:GetItem", "dynamodb:PutItem"]
    resources = [aws_dynamodb_table.finops["users"].arn]
  }
  statement {
    sid       = "RequestLog"
    actions   = ["dynamodb:PutItem"]
    resources = [aws_dynamodb_table.finops["requests"].arn]
  }
  # /quark8s/admin dashboard (services/workspace-gateway/admin.go) and the idle controller (idle.go): read-only.
  # Their Scan projections leave out github_ct and bob_ct; idle.go reads the Bedrock activity keys from realtime.
  statement {
    sid       = "AdminReadUsers"
    actions   = ["dynamodb:Scan"]
    resources = [aws_dynamodb_table.finops["users"].arn]
  }
  statement {
    sid       = "AdminReadLogs"
    actions   = ["dynamodb:Query"]
    resources = [aws_dynamodb_table.finops["requests"].arn, aws_dynamodb_table.finops["ledger"].arn]
  }
  statement {
    sid       = "AdminReadCounters"
    actions   = ["dynamodb:BatchGetItem"]
    resources = [aws_dynamodb_table.finops["realtime"].arn]
  }
  statement {
    sid       = "EncryptUserTokens"
    actions   = ["kms:Encrypt"]
    resources = [aws_kms_key.github_tokens.arn]
    condition {
      test     = "StringEquals"
      variable = "kms:EncryptionContext:purpose"
      values   = [local.github_token_purpose, local.bob_key_purpose, local.kiro_key_purpose, local.openrouter_key_purpose, local.anthropic_key_purpose, local.openai_key_purpose]
    }
  }
  # Manual SSH public keys stored on USER#<id> (ssh_keys_ct): workspace-gateway both seals them on save
  # and unseals them when provisioning or syncing ~/.ssh/authorized_keys, isolated by purpose so it still
  # cannot decrypt GitHub user tokens or Bob/Kiro API keys.
  statement {
    sid       = "EncryptDecryptSSHKeys"
    actions   = ["kms:Encrypt", "kms:Decrypt"]
    resources = [aws_kms_key.github_tokens.arn]
    condition {
      test     = "StringEquals"
      variable = "kms:EncryptionContext:purpose"
      values   = [local.ssh_keys_purpose]
    }
  }
}

# github-credential-provider: read the OAuth client (refresh), read tokens, write refreshed pairs and leases.
data "aws_iam_policy_document" "github_provider" {
  statement {
    sid       = "ReadGitHubApp"
    actions   = ["secretsmanager:GetSecretValue"]
    resources = [data.aws_secretsmanager_secret.github_app.arn]
  }
  statement {
    sid       = "ReadRefreshUserTokens"
    actions   = ["dynamodb:GetItem", "dynamodb:UpdateItem"]
    resources = [aws_dynamodb_table.finops["users"].arn]
  }
  statement {
    sid       = "UseUserTokenKey"
    actions   = ["kms:Decrypt", "kms:Encrypt"]
    resources = [aws_kms_key.github_tokens.arn]
    condition {
      test     = "StringEquals"
      variable = "kms:EncryptionContext:purpose"
      values   = [local.github_token_purpose]
    }
  }
  # Bob and Kiro API keys: decrypt only (the gateway writes them).
  statement {
    sid       = "DecryptAPIKeys"
    actions   = ["kms:Decrypt"]
    resources = [aws_kms_key.github_tokens.arn]
    condition {
      test     = "StringEquals"
      variable = "kms:EncryptionContext:purpose"
      values   = [local.bob_key_purpose, local.kiro_key_purpose, local.openrouter_key_purpose, local.anthropic_key_purpose, local.openai_key_purpose]
    }
  }
}

resource "aws_iam_role_policy" "github" {
  for_each = {
    "workspace-gateway"          = data.aws_iam_policy_document.github_gateway.json
    "github-credential-provider" = data.aws_iam_policy_document.github_provider.json
  }
  name   = "github-user-tokens"
  role   = aws_iam_role.github[each.key].name
  policy = each.value
}

output "github_token_kms_key_arn" {
  value = aws_kms_key.github_tokens.arn
}
