# OIDC settings rendered into oauth2-proxy (`just oauth2-proxy`) and workspace-gateway (`just gateway-deploy`).
# Kept in a separate file from edge.tf because eks-quark8s-min-1 symlinks edge.tf and declares its own OIDC variables.

variable "oidc_issuer_url" {
  description = "OIDC issuer for oauth2-proxy and the workspace gateway. Register https://<platform_hostname>/oauth2/callback with this provider."
  type        = string
  default     = "https://idp.example.com/oidc/endpoint/default"

  validation {
    condition     = startswith(var.oidc_issuer_url, "https://") && !strcontains(var.oidc_issuer_url, "\"")
    error_message = "oidc_issuer_url must be an https URL."
  }
}

variable "oidc_email_domains" {
  description = "Email domains oauth2-proxy accepts."
  type        = list(string)
  default     = ["example.com"]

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

output "oidc_issuer_url" {
  value = var.oidc_issuer_url
}

output "oidc_email_domains" {
  value = var.oidc_email_domains
}

output "oidc_groups_claim" {
  value = var.oidc_groups_claim
}

output "oidc_allowed_groups" {
  value = var.oidc_allowed_groups
}
