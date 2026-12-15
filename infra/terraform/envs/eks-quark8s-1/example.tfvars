# Copy to eks-quark8s-1.local.auto.tfvars.

# Repository with the image-build workflows (uses GitHub's immutable OIDC subject).
# gh api repos/OWNER/REPO --jq '{owner:.owner.login, owner_id:.owner.id, repo:.name, repo_id:.id}'
github_owner     = "your-org"
github_owner_id  = "0"
github_repo_name = "your-image-repo"
github_repo_id   = "0"

# Optional: Bedrock is off unless set. Its group must be able to sign in (oidc.tf).
# enable_bedrock      = true
# oidc_allowed_groups = ["quark8s_admins", "quark8s_users", "quark8s_profile_engineering", "quark8s_profile_bedrock_users"]

# Optional gateway group policy; defaults in oidc.tf.
# admin_groups   = ["quark8s_admins"]
# persona_groups = ["quark8s_profile_engineering=engineering"]
# bedrock_groups = ["quark8s_profile_bedrock_users"]
