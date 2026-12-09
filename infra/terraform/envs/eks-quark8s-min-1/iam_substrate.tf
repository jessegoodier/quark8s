# EKS Pod Identity for the two Substrate service accounts that need AWS (k8s/substrate/README.md §3).
# SA names match overlay/aws and the vendored manifests: ate-system/ate-api-server and ate-system/atelet.
locals {
  substrate_namespace        = "ate-system"
  substrate_service_accounts = toset(["ate-api-server", "atelet"])
  snapshot_bucket_arn        = aws_s3_bucket.this["snapshots"].arn
  assets_bucket_arn          = aws_s3_bucket.this["assets"].arn
}

data "aws_iam_policy_document" "pod_identity_trust" {
  statement {
    actions = ["sts:AssumeRole", "sts:TagSession"]
    principals {
      type        = "Service"
      identifiers = ["pods.eks.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "substrate" {
  for_each           = local.substrate_service_accounts
  name               = "${var.cluster_name}-substrate-${each.key}"
  assume_role_policy = data.aws_iam_policy_document.pod_identity_trust.json
}

# Associations belong to the cluster, so they go with it while hibernated; the roles and policies stay.
resource "aws_eks_pod_identity_association" "substrate" {
  for_each        = toset([for sa in local.substrate_service_accounts : sa if !var.hibernate])
  cluster_name    = module.eks[0].cluster_name
  namespace       = local.substrate_namespace
  service_account = each.key
  role_arn        = aws_iam_role.substrate[each.key].arn
}

# Both roles: whole snapshot bucket (S3 has no per-actor scoping in v1.0.0).
data "aws_iam_policy_document" "snapshots_rw" {
  statement {
    sid       = "ListSnapshotBucket"
    actions   = ["s3:ListBucket", "s3:GetBucketLocation"]
    resources = [local.snapshot_bucket_arn]
  }
  statement {
    sid = "SnapshotObjects"
    actions = [
      "s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:AbortMultipartUpload",
      # Needed when the objectstore control sidecar copies object tags during CopyObject.
      "s3:GetObjectTagging", "s3:PutObjectTagging",
    ]
    resources = ["${local.snapshot_bucket_arn}/*"]
  }
}

resource "aws_iam_role_policy" "snapshots_rw" {
  for_each = aws_iam_role.substrate
  name     = "snapshots-rw"
  role     = each.value.name
  policy   = data.aws_iam_policy_document.snapshots_rw.json
}

# atelet only: read-only gVisor mirror + ECR pull for actor images (its kubelet credential-provider subprocess
# authenticates as this role; IMDS hop limit 1 blocks the node-role fallback). Pulls are scoped to this account/region.
data "aws_iam_policy_document" "atelet_extra" {
  statement {
    sid       = "ReadAssetsBucket"
    actions   = ["s3:ListBucket"]
    resources = [local.assets_bucket_arn]
  }
  statement {
    sid       = "ReadAssetsObjects"
    actions   = ["s3:GetObject"]
    resources = ["${local.assets_bucket_arn}/*"]
  }
  dynamic "statement" {
    for_each = var.image_registry == "ecr" ? [1] : []
    content {
      sid       = "EcrAuth"
      actions   = ["ecr:GetAuthorizationToken"]
      resources = ["*"]
    }
  }
  dynamic "statement" {
    for_each = var.image_registry == "ecr" ? [1] : []
    content {
      sid       = "EcrPull"
      actions   = ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer", "ecr:BatchCheckLayerAvailability"]
      resources = [for repo in aws_ecr_repository.this : repo.arn]
    }
  }
}

resource "aws_iam_role_policy" "atelet_extra" {
  name   = "assets-ro-and-ecr-pull"
  role   = aws_iam_role.substrate["atelet"].name
  policy = data.aws_iam_policy_document.atelet_extra.json
}
