# The minimal environment has its own Terraform state and kube context.
minimal_tf_dir := "infra/terraform/envs/eks-quark8s-min-1"
minimal_cluster := "eks-quark8s-min-1"

# Initialize the dedicated state key after the shared state bucket has been bootstrapped.
[doc("Initialize the minimal AWS Terraform environment.")]
minimal-init *flags: _aws-login
    #!/usr/bin/env bash
    set -euo pipefail
    bucket=$(just _tf-state-bucket)
    terraform -chdir={{minimal_tf_dir}} init -input=false -backend-config="bucket=$bucket" {{flags}}

# Fail before Terraform init. `just --list` prints the parameter name, and copying it
# (`just minimal-plan vars`) otherwise spends an init on a path that is not a file.
[private]
_minimal-tfvars path:
    #!/usr/bin/env bash
    set -euo pipefail
    file={{quote(absolute_path(path))}}
    if [[ -f "$file" ]]; then
        exit 0
    fi
    printf 'No tfvars file at %s\n' "$file" >&2
    printf 'Copy %s/example.tfvars, set the Route 53 zone, domain, hostname, and registry namespace, then pass that path:\n' {{quote(minimal_tf_dir)}} >&2
    printf '  just minimal-plan /path/to/minimal.tfvars\n' >&2
    exit 1

[doc("Plan minimal AWS: just minimal-plan /path/to/minimal.tfvars")]
minimal-plan vars: (_minimal-tfvars vars) minimal-init
    terraform -chdir={{minimal_tf_dir}} plan -var-file={{quote(absolute_path(vars))}} -out=tfplan

[doc("Provision and deploy minimal AWS. Pass an age-encrypted bootstrap file on first use.")]
minimal-up vars bootstrap="": (minimal-plan vars)
    terraform -chdir={{minimal_tf_dir}} apply tfplan
    just tf_dir={{minimal_tf_dir}} cluster={{minimal_cluster}} kubeconfig verify-k8s-apis
    scripts/minimal_aws.py deploy --install {{if bootstrap == "" { "" } else { "--bootstrap " + quote(bootstrap) } }}
    just tf_dir={{minimal_tf_dir}} cluster={{minimal_cluster}} edge
    just minimal-plan {{quote(vars)}}
    terraform -chdir={{minimal_tf_dir}} apply tfplan
    scripts/minimal_aws.py sso

[doc("Publish and deploy updated platform and workspace images to minimal AWS.")]
minimal-deploy:
    scripts/minimal_aws.py deploy
    scripts/minimal_aws.py sso

[doc("Build and publish minimal AWS images with the selected registry.")]
minimal-publish registry namespace *options:
    scripts/minimal_aws.py publish {{quote(registry)}} {{quote(namespace)}} {{options}}

[doc("Reapply the network policies for the minimal AWS environment.")]
minimal-netpol:
    scripts/minimal_aws.py netpol

[doc("Probe the minimal AWS network policy using the installed services.")]
minimal-netpol-probe *options:
    scripts/netpol-probe.py --context {{minimal_cluster}} --minimal {{options}}

# Same chart as `just monitoring` (90 days on a gp3 volume). Network policy first: Prometheus scrapes pod and node
# IPs in this cluster's VPC, and the managed manifests name 10.42.0.0/16. Workspaces are left as they are.
[doc("Install/upgrade Prometheus and Grafana on the minimal cluster, for /quark8s/admin/resources.")]
monitoring-minimal:
    just minimal-netpol
    just cluster={{minimal_cluster}} monitoring
    scripts/minimal_aws.py prometheus

[doc("Forward Grafana on the minimal cluster to localhost:3000 and print the admin password.")]
grafana-minimal port="3000":
    just cluster={{minimal_cluster}} grafana {{port}}
