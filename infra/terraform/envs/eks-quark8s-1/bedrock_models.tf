locals {
  # Allowlisted models. Every call goes through a tagged application inference profile copied from the global.
  # system profile; create them with scripts/aws-create-inference-profiles.py (AGENTS.md: never call a model
  # without one). Names: anthropic-<family>-engineering-quark8s-t4.
  bedrock_families = ["claude-sonnet-5-5", "claude-opus-5-5", "claude-haiku-5-5"]
  bedrock_app_profiles = !local.bedrock_profiles_enabled ? {} : { for f in local.bedrock_families : f => one([
    for p in data.aws_bedrock_inference_profiles.application[0].inference_profile_summaries :
    p.inference_profile_arn if p.inference_profile_name == "anthropic-${f}-engineering-quark8s-t4"
  ]) }
  # Global CRIS: the source-region model plus the region-less global model ARN, each only through our profiles.
  bedrock_model_arns = flatten([for f in local.bedrock_families : [
    "arn:aws:bedrock:${var.region}::foundation-model/anthropic.${f}",
    "arn:aws:bedrock:::foundation-model/anthropic.${f}",
  ]])
}

data "aws_bedrock_inference_profiles" "application" {
  count = local.bedrock_profiles_enabled ? 1 : 0
  type  = "APPLICATION"
}
