# Orchestrators, tools and access

Open **Dashboard** and choose **Quark**, **T3 Code** or **Paperclip** at `/quark8s/setup`. All three use the same persistent
Linux home and VSCodium editor. You must pick one, including when creating an extra workspace.
The dashboard shows the selected app, installed tools, image and update status.

To change apps, save your work and choose **Switch orchestrator** in Dashboard or Settings.
Confirm the restart. This stops running tasks and applies the latest version for your persona.
Open the workspace again to start the selected app. Your files stay in `/home/dev`. Each app keeps
its own history and schedule. Only the active app runs. T3 signs the browser in
with a one-time pairing token. Switching workspaces affects all tabs in the browser profile.

A persona selects the installed tools. Your SSO groups determine your team default.

| Persona | Assigned to | Tools |
| --- | --- | --- |
| `base` | Everyone else | Claude Code, Codex, Kiro, Bob, VSCodium |
| `engineering` | `quark8s_profile_engineering` | Same tools as `base` |
| `sre` | Admin-created extras only | Base plus Pi, AWS CLI, Google Cloud CLI and Azure CLI. Bring your own credentials. |

Sign in from the workspace with `claude auth login`, `codex login --device-auth` and `kiro-cli login`. SRE
workspaces also support `/login` inside `pi`. Run `bob` to review its terms, and save its API key on the settings page.
Instead of `kiro-cli login`, users with Kiro Pro or higher can save a Kiro API key on the settings page.

## Paperclip and scheduled work

Open Paperclip and name your organization. Add an agent, assign it a routine and enable a schedule.
Each workspace keeps its own board and database in `~/.paperclip`. Your workspace sign-in grants
access to that board. Anyone with access to the workspace can use it.

While Paperclip is selected, the workspace checks active routines, eligible agent heartbeats, issue
monitor checks and scheduled retries. A running or queued agent keeps it awake. If the next task
is less than five minutes away, the workspace stays up. Otherwise the gateway aims to resume it
two minutes before that task. Frequent heartbeats can keep a workspace running continuously.

Scheduled wakes require a running cluster, available capacity and fresh SSO. Sign in again after
SSO expires. A webhook or a plugin's own timer cannot wake a sleeping workspace through this check.
After switching back to Paperclip, open it once so the gateway can read its schedule again.

## Amazon Bedrock

On AWS, membership in a configured `BEDROCK_GROUPS` group (currently `quark8s_profile_bedrock_users`)
at workspace creation enables Claude Code through the metered proxy. The gateway stores this grant per workspace.
An engineer in both groups gets engineering tools and Bedrock with any orchestrator. Admin rights alone grant no Bedrock.
Bedrock is off unless you turn it on: kind omits it, minimal EKS requires `bedrock_enabled`, and managed EKS
(eks-quark8s-1) requires `enable_bedrock = true` with every `bedrock_groups` group also in `oidc_allowed_groups`.
With it off, the gateway gets no `BEDROCK_GROUPS`, so nobody is granted.

Changing group membership affects future claims. Existing grants persist across retries, image updates and
orchestrator switches. To revoke an existing grant, remove the group and retire the granted workspace.
Back up files before removing a workspace.


## How someone gets a persona

1. They sign in, and their groups come with them (from your SSO, or from `.env` on a local cluster).
2. They create their workspace. The rules are checked in order, and the **first one whose group they are in wins**. With no
   match they get `base`.
3. The workspace keeps that persona. Changing the rules or their groups later only affects new workspaces.

An admin can choose a persona when creating a main workspace, and add extra workspaces under
**Advanced settings → New workspace**. SRE is available only for extra workspaces. The rules in force are listed there too, under **Persona rules**.

## Make someone an admin

Admin rights are separate from personas. They come from the group `quark8s_admins`, and joining or leaving it doesn't change
anyone's workspace: an admin's persona comes from their other groups, like anyone else's.

| Groups                                                           | Admin? | Persona       |
| ---------------------------------------------------------------- | ------ | ------------- |
| `quark8s_users`                                                  | no     | `base`        |
| `quark8s_users`, `quark8s_admins`                                | yes    | `base`        |
| `quark8s_users`, `quark8s_profile_engineering`                   | no     | `engineering` |
| `quark8s_users`, `quark8s_profile_engineering`, `quark8s_admins` | yes    | `engineering` |

- **Local cluster:** put `quark8s_admins` in `QUARK8S_GROUPS` in `.env`, then run `just kind-up`.
- **Hosted on AWS:** add them to `quark8s_admins` in your SSO. It takes effect when their sign-in refreshes (up to 12 hours),
  or sooner if they sign in again.

Don't write a persona rule for `quark8s_admins`: that would tie the two together again.

## Change the rules on a local cluster

The rules are `QUARK8S_PERSONAS` in `.env`: `group=persona`, separated by commas.

```sh
QUARK8S_PERSONAS=quark8s_profile_engineering=engineering,data_team=base
```

Set them with `just install` (under advanced settings) or edit `.env`, then run `just kind-up`.

A local cluster has no real sign-in: everyone who opens it is the one person in `QUARK8S_EMAIL`, in the groups in
`QUARK8S_GROUPS`. An admin can create a separate `sre` workspace under **Advanced settings → New workspace**.
On EKS, the first image push creates and registers its digest-pinned template.

To see what someone else would get, `just kind-as jane@example.com quark8s_profile_engineering` signs you in as them until
the next `just kind-up`.

## Add a persona on a local cluster

1. Copy a template. Its file name is the persona's name: lowercase letters, digits and `-`.
   ```sh
   cp k8s/workspaces/template-base.yaml k8s/workspaces/template-data.yaml
   ```
2. Edit the copy. The useful parts are under `containers:`:
   - `image`: one ending `/workspace/base@sha256:…` or `/workspace/sre@sha256:…` means this repo's image. Any other image
     must be pinned by digest, and the cluster must be able to pull it.
   - `env`: tool settings only. Leave `WORKSPACE_UI` and Bedrock settings to the gateway.

   Leave `volumes` and `volumeMounts` alone, or workspaces can't move between personas. On a local cluster `metadata` and
   `resources` are filled in for you.
3. Update the tool summary in `services/workspace-gateway/setup.go` and test all three orchestrators.
4. Give it to a group, then run `just kind-up`:
   ```sh
   QUARK8S_PERSONAS=data_team=data,quark8s_profile_engineering=engineering
   ```

## Change or remove a persona on a local cluster

Edit or delete its template, run `just kind-up`, then `just kind-migrate` to update the workspaces already on it. A removed
persona's workspaces become `base`. Files in `/home/dev` are kept; anything running in the workspace stops.

Remove its rules from `QUARK8S_PERSONAS` too: `kind-up` refuses a rule for a persona that doesn't exist.

## Hosted on AWS

Here the rules are shared by everyone, so they are reviewed Terraform variables, not anyone's `.env`. On managed EKS
(eks-quark8s-1) each is one variable in [oidc.tf](../infra/terraform/envs/eks-quark8s-1/oidc.tf), with defaults there
and per-environment values in its `*.local.auto.tfvars`. `just gateway-deploy` and `just oauth2-proxy` render them
into the manifests as written (`scripts/render_platform_config.py`); nothing is inferred from a group's name.

- **Rules:** `persona_groups` (the gateway's `PERSONA_GROUPS`), ordered `group=persona` pairs.
- **Who can sign in:** `oidc_allowed_groups` (oauth2-proxy's `allowed_groups`). Every group in a rule, every admin
  group and, with Bedrock on, every Bedrock group must also be listed; Terraform and the render script both check.
- **Who is an admin:** `admin_groups` (`ADMIN_GROUPS`). Who may use extra workspaces: `multi_workspace_groups`.
- **Who gets Bedrock:** `bedrock_groups` (`BEDROCK_GROUPS`), only with `enable_bedrock = true`.

The values in [deployment.yaml](../k8s/platform/workspace-gateway/deployment.yaml) and
[values.yaml](../k8s/platform/oauth2-proxy/values.yaml) are the samples the render starts from.

Groups and their members are managed in your SSO, not in quark8s. **Admin → Groups** shows who was in what when they last
visited.

To add a persona, follow the local steps, and also give the template its own `metadata.name` (`workspace-<persona>-v1`), list
its files in [k8s/platform/workspace-gateway/kustomization.yaml](../k8s/platform/workspace-gateway/kustomization.yaml), and
add the template to `TEMPLATES` in [scripts/image-push.py](../scripts/image-push.py) so it gets new images. Then run
`just gateway-deploy`.

To move every workspace on one persona to another: `scripts/workspace.py migrate --assign OLD=NEW`.
