# Offline security-policy tests for eks-quark8s-1 (no AWS credentials required).
# Asserts IAM trust/condition invariants, private EKS/bastion posture (and that the public API CIDR list refuses wide ranges), prompt-log bucket protections,
# and the opt-in AWS Budgets Bedrock hard-stop kill switch.

mock_provider "aws" {
  override_during = plan

  mock_data "aws_availability_zones" {
    defaults = { names = ["us-east-1a", "us-east-1b", "us-east-1c"] }
  }
  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012" }
  }
  mock_data "aws_lbs" {
    defaults = { arns = [] }
  }
  mock_data "aws_iam_policy_document" {
    defaults = { json = "{\"Version\":\"2012-10-17\",\"Statement\":[]}" }
  }
  mock_data "aws_bedrock_inference_profiles" {
    defaults = {
      inference_profile_summaries = [
        {
          inference_profile_name = "anthropic-claude-sonnet-5-5-engineering-quark8s-t4"
          inference_profile_arn  = "arn:aws:bedrock:us-east-1:123456789012:application-inference-profile/sonnet"
        },
        {
          inference_profile_name = "anthropic-claude-opus-5-5-engineering-quark8s-t4"
          inference_profile_arn  = "arn:aws:bedrock:us-east-1:123456789012:application-inference-profile/opus"
        },
        {
          inference_profile_name = "anthropic-claude-haiku-5-5-engineering-quark8s-t4"
          inference_profile_arn  = "arn:aws:bedrock:us-east-1:123456789012:application-inference-profile/haiku"
        }
      ]
    }
  }
  mock_resource "aws_acm_certificate" {
    defaults = { domain_validation_options = [] }
  }
  mock_resource "aws_kms_key" {
    defaults = { arn = "arn:aws:kms:us-east-1:123456789012:key/12345678-1234-1234-1234-123456789012" }
  }
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::123456789012:role/mock-role" }
  }
  mock_resource "aws_s3_bucket" {
    defaults = {
      id  = "eks-quark8s-1-prompt-logs-123456789012"
      arn = "arn:aws:s3:::eks-quark8s-1-prompt-logs-123456789012"
    }
  }
  mock_resource "aws_dynamodb_table" {
    defaults = { arn = "arn:aws:dynamodb:us-east-1:123456789012:table/mock-table" }
  }
}

override_module {
  target = module.eks
  outputs = {
    cluster_name              = "eks-quark8s-1"
    cluster_security_group_id = "sg-0123456789abcdef0"
    node_security_group_id    = "sg-0123456789abcdef1"
    eks_managed_node_groups   = {}
  }
}

override_module {
  target = module.vpc
  outputs = {
    vpc_id                  = "vpc-1234567890abcdef0"
    vpc_cidr_block          = "10.42.0.0/16"
    private_subnets         = ["subnet-1", "subnet-2", "subnet-3"]
    private_route_table_ids = ["rtb-1"]
  }
}

override_module {
  target = module.aws_lb_controller_pod_identity
  outputs = {
    iam_role_arn = "arn:aws:iam::123456789012:role/eks-quark8s-1-aws-lb-controller"
  }
}

override_module {
  target = module.ebs_csi_pod_identity
  outputs = {
    iam_role_arn = "arn:aws:iam::123456789012:role/eks-quark8s-1-ebs-csi"
  }
}

variables {
  dns_zone_id      = "Z123456789"
  github_owner     = "example-org"
  github_owner_id  = "12345678"
  github_repo_name = "quark8s"
  github_repo_id   = "87654321"
}

run "default_security_invariants" {
  command = plan

  assert {
    condition     = !aws_instance.bastion[0].associate_public_ip_address && aws_instance.bastion[0].metadata_options[0].http_tokens == "required" && aws_instance.bastion[0].metadata_options[0].http_put_response_hop_limit == 1
    error_message = "Bastion must be private with IMDSv2 required and hop limit 1."
  }

  assert {
    condition     = length(aws_iam_role.bedrock_invoker) == 0 && length(aws_iam_role.finops_proxy) == 0 && length(aws_s3_bucket.prompt_logs) == 0 && length(output.bedrock_model_profiles) == 0
    error_message = "Bedrock IAM, prompt-log bucket, and inference profile lookups must stay disabled when enable_bedrock is false."
  }

  assert {
    condition     = length(aws_budgets_budget.bedrock) == 0 && length(aws_budgets_budget_action.bedrock_stop) == 0 && length(aws_iam_policy.bedrock_stop) == 0
    error_message = "Bedrock budget hard-stop resources must stay disabled when enable_bedrock is false."
  }
}

run "bedrock_enabled_security_invariants" {
  command = plan

  variables {
    enable_bedrock      = true
    oidc_allowed_groups = ["quark8s_admins", "quark8s_users", "quark8s_profile_engineering", "quark8s_profile_bedrock_users"]
  }

  assert {
    condition     = aws_iam_role.bedrock_invoker[0].max_session_duration == 3600 && aws_iam_role.bedrock_invoker[0].force_detach_policies == true
    error_message = "bedrock_invoker must cap session duration at 1h and allow detaching emergency stop policies on destroy."
  }

  assert {
    condition     = length(output.bedrock_model_profiles) == 3
    error_message = "All three Bedrock application inference profiles must resolve."
  }

  assert {
    condition     = aws_s3_bucket_public_access_block.prompt_logs[0].block_public_acls && aws_s3_bucket_public_access_block.prompt_logs[0].block_public_policy && aws_s3_bucket_public_access_block.prompt_logs[0].ignore_public_acls && aws_s3_bucket_public_access_block.prompt_logs[0].restrict_public_buckets
    error_message = "Prompt log bucket must block all public access."
  }

  assert {
    condition     = length(aws_budgets_budget.bedrock) == 0 && length(aws_budgets_budget_action.bedrock_stop) == 0 && length(aws_iam_policy.bedrock_stop) == 0
    error_message = "Bedrock budget hard-stop resources must stay disabled when bedrock_monthly_budget_usd is null."
  }
}

run "bedrock_budget_hard_stop_is_least_privilege" {
  command = plan

  variables {
    enable_bedrock             = true
    oidc_allowed_groups        = ["quark8s_admins", "quark8s_users", "quark8s_profile_engineering", "quark8s_profile_bedrock_users"]
    bedrock_monthly_budget_usd = 500
    bedrock_budget_alert_email = "finops@example.com"
  }

  assert {
    condition     = length(aws_budgets_budget.bedrock) == 1 && aws_budgets_budget.bedrock[0].limit_amount == "500.0"
    error_message = "Monthly Bedrock budget must be configured at 500.0 USD."
  }

  assert {
    condition = (
      jsondecode(aws_iam_policy.bedrock_stop[0].policy).Statement[0].Effect == "Deny" &&
      jsondecode(aws_iam_policy.bedrock_stop[0].policy).Statement[0].Action == "bedrock:InvokeModel*" &&
      jsondecode(aws_iam_policy.bedrock_stop[0].policy).Statement[0].Resource == "*"
    )
    error_message = "Emergency stop policy must explicitly Deny bedrock:InvokeModel* on *."
  }

  assert {
    condition = (
      jsondecode(aws_iam_role.bedrock_budget_action[0].assume_role_policy).Statement[0].Principal.Service == "budgets.amazonaws.com" &&
      jsondecode(aws_iam_role.bedrock_budget_action[0].assume_role_policy).Statement[0].Condition.StringEquals["aws:SourceAccount"] == "123456789012" &&
      contains(
        jsondecode(aws_iam_role.bedrock_budget_action[0].assume_role_policy).Statement[0].Condition.ArnLike["aws:SourceArn"],
        "arn:aws:budgets::123456789012:budget/eks-quark8s-1-bedrock"
      )
    )
    error_message = "Budget action role must only be assumable by budgets.amazonaws.com for this account and budget ARN."
  }

  assert {
    condition = (
      jsondecode(aws_iam_role_policy.bedrock_budget_action[0].policy).Statement[0].Resource == "arn:aws:iam::123456789012:role/eks-quark8s-1-bedrock-invoker" &&
      jsondecode(aws_iam_role_policy.bedrock_budget_action[0].policy).Statement[0].Condition.ArnEquals["iam:PolicyARN"] == "arn:aws:iam::123456789012:policy/eks-quark8s-1-bedrock-stop"
    )
    error_message = "Budget action policy must be scoped strictly to attaching/detaching bedrock_stop on bedrock_invoker."
  }

  assert {
    condition = (
      aws_budgets_budget_action.bedrock_stop[0].action_type == "APPLY_IAM_POLICY" &&
      aws_budgets_budget_action.bedrock_stop[0].approval_model == "AUTOMATIC" &&
      aws_budgets_budget_action.bedrock_stop[0].notification_type == "ACTUAL" &&
      aws_budgets_budget_action.bedrock_stop[0].action_threshold[0].action_threshold_value == 100 &&
      aws_budgets_budget_action.bedrock_stop[0].definition[0].iam_action_definition[0].policy_arn == "arn:aws:iam::123456789012:policy/eks-quark8s-1-bedrock-stop" &&
      contains(aws_budgets_budget_action.bedrock_stop[0].definition[0].iam_action_definition[0].roles, "eks-quark8s-1-bedrock-invoker")
    )
    error_message = "Budget stop action must automatically attach bedrock_stop to bedrock_invoker at 100% actual spend."
  }
}

run "no_github_push_role_without_a_repo" {
  command = plan

  variables {
    github_owner     = ""
    github_owner_id  = ""
    github_repo_name = ""
    github_repo_id   = ""
  }

  assert {
    condition     = length(aws_iam_role.github_images) == 0 && length(data.aws_iam_openid_connect_provider.github) == 0
    error_message = "The ECR push role must not exist unless all four github_* variables name a repository."
  }
}

run "bedrock_budget_requires_email" {
  command = plan

  variables {
    enable_bedrock             = true
    oidc_allowed_groups        = ["quark8s_admins", "quark8s_users", "quark8s_profile_engineering", "quark8s_profile_bedrock_users"]
    bedrock_monthly_budget_usd = 500
    bedrock_budget_alert_email = ""
  }

  expect_failures = [
    aws_budgets_budget.bedrock,
  ]
}

# Gateway group policy (oidc.tf): roles come only from their own variables, and every role's group can sign in.
run "group_policy_defaults" {
  command = plan

  assert {
    condition     = output.admin_groups == tolist(["quark8s_admins"]) && output.multi_workspace_groups == tolist(["quark8s_multi_workspaces"]) && output.persona_groups == tolist(["quark8s_profile_engineering=engineering"])
    error_message = "Default gateway group policy must match k8s/platform/workspace-gateway/deployment.yaml."
  }

  assert {
    condition     = !contains(output.oidc_allowed_groups, "quark8s_profile_bedrock_users")
    error_message = "With Bedrock off by default, the Bedrock group must not be able to sign in by default."
  }
}

run "admin_group_must_sign_in" {
  command = plan

  variables {
    admin_groups = ["quark8s_admins_typo"]
  }

  expect_failures = [var.admin_groups]
}

run "admin_groups_never_empty" {
  command = plan

  variables {
    admin_groups = []
  }

  expect_failures = [var.admin_groups]
}

run "multi_workspace_groups_never_empty" {
  command = plan

  variables {
    multi_workspace_groups = []
  }

  expect_failures = [var.multi_workspace_groups]
}

run "persona_group_must_sign_in" {
  command = plan

  variables {
    persona_groups = ["quark8s_profile_typo=engineering"]
  }

  expect_failures = [var.persona_groups]
}

run "persona_rule_needs_a_persona" {
  command = plan

  variables {
    persona_groups = ["quark8s_profile_engineering"]
  }

  expect_failures = [var.persona_groups]
}

run "bedrock_group_must_sign_in_when_bedrock_is_on" {
  command = plan

  variables {
    enable_bedrock = true
  }

  expect_failures = [var.bedrock_groups]
}

run "api_public_cidrs_refuse_the_whole_internet" {
  command = plan

  variables {
    api_public_cidrs = ["0.0.0.0/0"]
  }

  expect_failures = [var.api_public_cidrs]
}

run "api_public_cidrs_refuse_wide_ranges" {
  command = plan

  variables {
    api_public_cidrs = ["10.0.0.0/8"]
  }

  expect_failures = [var.api_public_cidrs]
}
