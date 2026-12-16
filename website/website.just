# Landing page (website/). Imported by the root justfile, which pins AWS_PROFILE/AWS_REGION and the kube context.

# Apply the landing page; DNS and the apex cert come from edge.tf (`just tf-plan && just tf-apply`, then `just edge`).
website-deploy:
    kubectl kustomize website \
        | scripts/render_platform_config.py website --tf-dir {{tf_dir}} \
        | kubectl --context {{cluster}} apply -f -
    kubectl --context {{cluster}} -n website rollout status deployment/website --timeout=2m
