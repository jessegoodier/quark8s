# OIDC settings and gateway group policy rendered into oauth2-proxy (`just oauth2-proxy`) and workspace-gateway
# (`just gateway-deploy`).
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
  description = "SSO groups that may sign in. admin_groups, the persona_groups groups and, with Bedrock on, bedrock_groups must be listed here too."
  type        = list(string)
  # No Bedrock group: Bedrock is off by default. Add bedrock_groups here when you set enable_bedrock = true.
  default = ["quark8s_admins", "quark8s_users", "quark8s_profile_engineering"]

  validation {
    condition     = length(var.oidc_allowed_groups) > 0 && alltrue([for group in var.oidc_allowed_groups : can(regex("^[A-Za-z0-9_-]+$", group))])
    error_message = "oidc_allowed_groups needs at least one group name."
  }
}

# Group policy for the workspace gateway. Each variable below is one gateway env var, rendered exactly as written
# (scripts/render_platform_config.py). Nothing is inferred from a group's name, so a group added to
# oidc_allowed_groups only lets people sign in.

variable "admin_groups" {
  description = "SSO groups whose members are quark8s admins (gateway ADMIN_GROUPS): admin pages, advanced settings, every persona, SSH."
  type        = list(string)
  default     = ["quark8s_admins"]

  validation {
    # Never empty: the gateway reads an empty ADMIN_GROUPS as unset and falls back to quark8s_admins.
    condition     = length(var.admin_groups) > 0 && alltrue([for group in var.admin_groups : can(regex("^[A-Za-z0-9_-]+$", group))])
    error_message = "admin_groups needs at least one group name."
  }

  validation {
    # An admin group nobody can sign in with grants nothing and is almost always a typo.
    condition     = alltrue([for group in var.admin_groups : contains(var.oidc_allowed_groups, group)])
    error_message = "Every admin_groups entry must also be in oidc_allowed_groups."
  }
}

variable "multi_workspace_groups" {
  description = "SSO groups whose members may use the extra workspaces they have without being admins (gateway MULTI_WORKSPACE_GROUPS). Creating one stays admins only."
  type        = list(string)
  default     = ["quark8s_multi_workspaces"]

  validation {
    # Never empty, for the same fallback reason as admin_groups. Name a group nobody is in to grant it to no one.
    condition     = length(var.multi_workspace_groups) > 0 && alltrue([for group in var.multi_workspace_groups : can(regex("^[A-Za-z0-9_-]+$", group))])
    error_message = "multi_workspace_groups needs at least one group name."
  }
}

variable "persona_groups" {
  description = "Ordered group=persona rules for a new main workspace (gateway PERSONA_GROUPS). The first rule whose group the user is in wins; no match gets the default persona. Empty: everyone gets the default persona."
  type        = list(string)
  default     = ["quark8s_profile_engineering=engineering"]

  validation {
    condition     = alltrue([for rule in var.persona_groups : can(regex("^[A-Za-z0-9_-]+=[a-z0-9-]+$", rule))])
    error_message = "Each persona_groups entry must be <group>=<persona>, e.g. quark8s_profile_engineering=engineering."
  }

  validation {
    condition     = alltrue([for rule in var.persona_groups : contains(var.oidc_allowed_groups, split("=", rule)[0])])
    error_message = "Every persona_groups group must also be in oidc_allowed_groups."
  }
}

variable "bedrock_groups" {
  description = "SSO groups granted Bedrock (gateway BEDROCK_GROUPS). Only used when enable_bedrock is true; otherwise the gateway gets no Bedrock groups and nobody is granted."
  type        = list(string)
  default     = ["quark8s_profile_bedrock_users"]

  validation {
    condition     = alltrue([for group in var.bedrock_groups : can(regex("^[A-Za-z0-9_-]+$", group))])
    error_message = "bedrock_groups entries must be group names."
  }

  validation {
    # Only checked with Bedrock on, so the default needs no Bedrock group in oidc_allowed_groups.
    condition     = !var.enable_bedrock || alltrue([for group in var.bedrock_groups : contains(var.oidc_allowed_groups, group)])
    error_message = "With enable_bedrock = true, every bedrock_groups entry must also be in oidc_allowed_groups."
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

output "admin_groups" {
  value = var.admin_groups
}

output "multi_workspace_groups" {
  value = var.multi_workspace_groups
}

output "persona_groups" {
  value = var.persona_groups
}

output "bedrock_groups" {
  value = var.bedrock_groups
}
