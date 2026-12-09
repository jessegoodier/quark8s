# Landing page (website/). Imported by the root justfile, which pins AWS_PROFILE/AWS_REGION and the kube context.

# Apply the landing page; DNS and the apex cert come from edge.tf (`just tf-plan && just tf-apply`, then `just edge`).
website-deploy:
    kubectl --context {{cluster}} apply -k website
    kubectl --context {{cluster}} -n website rollout status deployment/website --timeout=2m
