# Copy to eks-quark8s-1.local.auto.tfvars.

# Repository with the image-build workflows (uses GitHub's immutable OIDC subject).
# gh api repos/OWNER/REPO --jq '{owner:.owner.login, owner_id:.owner.id, repo:.name, repo_id:.id}'
github_owner     = "your-org"
github_owner_id  = "0"
github_repo_name = "your-image-repo"
github_repo_id   = "0"
