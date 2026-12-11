locals { minimal_aws = true }

variable "image_registry" {
  description = "Registry for quark8s images. Public GHCR and Docker Hub repositories support anonymous Substrate pulls."
  type        = string
  default     = "ghcr"

  validation {
    condition     = contains(["ecr", "ghcr", "dockerhub"], var.image_registry)
    error_message = "image_registry must be ecr, ghcr, or dockerhub."
  }
}

variable "registry_namespace" {
  description = "GHCR or Docker Hub owner for public quark8s images."
  type        = string
  default     = ""

  validation {
    condition     = var.image_registry == "ecr" || can(regex("^[a-z0-9][a-z0-9_-]*$", var.registry_namespace))
    error_message = "Set registry_namespace to a lowercase registry owner when using GHCR or Docker Hub."
  }
}

variable "bedrock_enabled" {
  description = "Deploy the Bedrock FinOps proxy and persona, using tagged application inference profiles."
  type        = bool
  default     = false
}

variable "bedrock_prompt_logs" {
  description = "Keep a prompt-log bucket with 90-day retention. Independent of Bedrock so disabling inference preserves existing logs."
  type        = bool
  default     = false
}

variable "oidc_issuer_url" {
  description = "OIDC issuer for oauth2-proxy and the workspace gateway. Register https://<platform_hostname>/oauth2/callback with this provider."
  type        = string

  validation {
    condition     = startswith(var.oidc_issuer_url, "https://") && !strcontains(var.oidc_issuer_url, "\"")
    error_message = "oidc_issuer_url must be an https URL."
  }
}

variable "oidc_email_domains" {
  description = "Email domains oauth2-proxy accepts."
  type        = list(string)

  validation {
    condition     = length(var.oidc_email_domains) > 0 && alltrue([for domain in var.oidc_email_domains : can(regex("^[A-Za-z0-9.-]+$", domain))])
    error_message = "oidc_email_domains needs at least one domain name."
  }
}

variable "oidc_groups_claim" {
  description = "ID token claim that lists group memberships. The workspace gateway checks the same claim."
  type        = string
  default     = "group_claims"

  validation {
    condition     = can(regex("^[A-Za-z0-9_-]+$", var.oidc_groups_claim))
    error_message = "oidc_groups_claim must be a single claim name."
  }
}

variable "oidc_allowed_groups" {
  description = "SSO groups that may sign in. Persona and admin groups must be in this list."
  type        = list(string)
  default     = ["quark8s_admins", "quark8s_users", "quark8s_profile_bedrock_users", "quark8s_profile_engineering"]

  validation {
    condition     = length(var.oidc_allowed_groups) > 0 && alltrue([for group in var.oidc_allowed_groups : can(regex("^[A-Za-z0-9_-]+$", group))])
    error_message = "oidc_allowed_groups needs at least one group name."
  }
}

# Keep independently managed eks-quark8s-1 DNS records and other resources out of this state.
resource "terraform_data" "profile" {
  lifecycle {
    precondition {
      condition     = var.cluster_name == "eks-quark8s-min-1" && !var.hibernate
      error_message = "The minimal profile uses eks-quark8s-min-1 and must stay awake until backups and restore are implemented."
    }
    precondition {
      condition     = !contains(["quark8s.example.com", "t4-stage.quark8s.example.com"], var.platform_domain) && !contains(["quark8s.example.com", "t4-stage.quark8s.example.com"], var.platform_hostname) && endswith(var.platform_hostname, ".${var.platform_domain}")
      error_message = "Choose a dedicated platform_domain and a platform_hostname below it for the minimal profile."
    }
    precondition {
      condition     = var.region == "us-east-1" && var.aws_profile == "default"
      error_message = "The minimal recipes and Substrate overlay use us-east-1 and default."
    }
  }
}

output "image_registry" { value = var.image_registry }
output "registry_namespace" { value = var.registry_namespace }
output "bedrock_enabled" { value = var.bedrock_enabled }
output "oidc_issuer_url" { value = var.oidc_issuer_url }
output "oidc_email_domains" { value = var.oidc_email_domains }
output "oidc_groups_claim" { value = var.oidc_groups_claim }
output "oidc_allowed_groups" { value = var.oidc_allowed_groups }
output "worker_desired_size" { value = var.worker_desired_size }
