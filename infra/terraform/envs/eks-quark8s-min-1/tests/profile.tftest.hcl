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
}

override_module {
  target = module.eks
  outputs = {
    cluster_name            = "eks-quark8s-min-1"
    eks_managed_node_groups = {}
  }
}

override_module {
  target = module.vpc
  outputs = {
    vpc_id                  = "vpc-1234567890abcdef0"
    vpc_cidr_block          = "10.43.0.0/16"
    private_subnets         = ["subnet-1234567890abcdef0"]
    private_route_table_ids = []
  }
}

variables {
  cluster_name       = "eks-quark8s-min-1"
  dns_zone_id        = "Z123456789"
  platform_domain    = "minimal.example.com"
  platform_hostname  = "workspace.minimal.example.com"
  registry_namespace = "example"
  oidc_issuer_url    = "https://idp.example.com/oidc/endpoint/default"
  oidc_email_domains = ["example.com"]
}

run "default_is_ghcr_without_bedrock" {
  command = plan
  assert {
    condition     = output.image_registry == "ghcr" && length(aws_ecr_repository.this) == 0
    error_message = "The default profile must use GHCR and create no ECR repositories."
  }
  assert {
    condition     = !output.bedrock_enabled && length(data.aws_bedrock_inference_profiles.application) == 0 && length(aws_iam_role.finops_proxy) == 0 && length(aws_s3_bucket.prompt_logs) == 0
    error_message = "Bedrock resources and lookup must be disabled by default."
  }
}

run "operators_reach_the_eks_api_only_through_ssm" {
  command = plan
  assert {
    condition     = !aws_instance.bastion[0].associate_public_ip_address && aws_instance.bastion[0].metadata_options[0].http_tokens == "required"
    error_message = "The bastion must have no public IP and require IMDSv2."
  }
}

run "ecr_provisions_workspace_repositories" {
  command = plan
  variables {
    image_registry     = "ecr"
    registry_namespace = ""
  }
  assert {
    condition     = contains(keys(aws_ecr_repository.this), "workspace/base") && !output.bedrock_enabled
    error_message = "Registry selection must keep inference disabled when Bedrock is not enabled."
  }
}

run "bedrock_requires_application_profiles" {
  command = plan
  variables {
    bedrock_enabled = true
  }
  assert {
    condition     = output.bedrock_enabled && length(aws_iam_role.bedrock_invoker) == 1 && length(output.bedrock_model_profiles) == 3
    error_message = "Bedrock must use its dedicated invoker and the application inference profiles when enabled."
  }
}

run "prompt_log_retention_is_independent_of_inference" {
  command = plan
  variables {
    bedrock_prompt_logs = true
  }
  assert {
    condition     = !output.bedrock_enabled && length(aws_iam_role.finops_proxy) == 0 && length(aws_s3_bucket.prompt_logs) == 1
    error_message = "Disabling inference must leave a configured log bucket in place."
  }
}
