cluster_name       = "eks-quark8s-min-1"
vpc_cidr           = "10.43.0.0/16"
dns_zone_id        = "REPLACE_WITH_ROUTE53_ZONE_ID"
platform_domain    = "minimal.example.com"
platform_hostname  = "workspace.minimal.example.com"
image_registry     = "ghcr"
registry_namespace = "your-org"
bedrock_enabled    = false
