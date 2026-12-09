# EKS outputs are null while hibernated (var.hibernate).
output "cluster_name" {
  value = one(module.eks[*].cluster_name)
}

output "cluster_endpoint" {
  value = one(module.eks[*].cluster_endpoint)
}

output "cluster_version" {
  value = one(module.eks[*].cluster_version)
}

# Substrate EXPECTED_JWT_ISSUER.
output "cluster_oidc_issuer_url" {
  value = one(module.eks[*].cluster_oidc_issuer_url)
}

output "kubectl_context" {
  value = one(module.eks[*].cluster_name)
}

output "region" {
  value = var.region
}

output "vpc_id" {
  value = module.vpc.vpc_id
}

output "vpc_cidr" {
  value = module.vpc.vpc_cidr_block
}

output "private_subnets" {
  value = module.vpc.private_subnets
}

output "node_security_group_id" {
  value = one(module.eks[*].node_security_group_id)
}

output "eks_managed_node_groups_iam_role_arns" {
  value = { for k, v in try(module.eks[0].eks_managed_node_groups, {}) : k => v.iam_role_arn }
}

# --- Agent Substrate ---

output "substrate_snapshot_bucket" {
  value = aws_s3_bucket.this["snapshots"].bucket
}

# SNAPSHOT_LOCATION
output "substrate_snapshot_location" {
  value = "s3://${aws_s3_bucket.this["snapshots"].bucket}/snapshots/"
}

output "substrate_assets_bucket" {
  value = aws_s3_bucket.this["assets"].bucket
}

output "ecr_registry" {
  value = "${local.account_id}.dkr.ecr.${var.region}.amazonaws.com"
}

# ATE_IMAGE_REPO
output "substrate_image_repo" {
  value = var.image_registry == "ecr" ? "${local.account_id}.dkr.ecr.${var.region}.amazonaws.com/substrate" : "ghcr.io/agent-substrate/substrate"
}

# ATE_IMAGE_TAG
output "substrate_image_tag" {
  value = var.substrate_image_tag
}

output "substrate_ecr_repository_names" {
  value = [for n in local.substrate_images : "substrate/${n}"]
}

# All repos: name => URL.
output "ecr_repository_urls" {
  value = { for k, r in aws_ecr_repository.this : k => r.repository_url }
}
