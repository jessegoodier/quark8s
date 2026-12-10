# Personas

A persona is a kind of workspace: which image it runs, so which tools it has, and what it may reach. You give personas to
**groups**, and people get one by being in a group. There is no per-person setting.

| Persona         | Group that gets it              | What it has                                                                                         |
| --------------- | ------------------------------- | --------------------------------------------------------------------------------------------------- |
| `base`          | everyone else                   | Quark, Claude Code, Codex                                                                           |
| `engineering`   | `quark8s_profile_engineering`   | `base`, plus Bob, Kiro and Pi                                                                       |
| `bedrock-users` | `quark8s_profile_bedrock_users` | Same tools as `engineering`, with Claude Code configured for Amazon Bedrock. **Hosted on AWS only** |

Sign in from the workspace with `claude auth login` and `codex login --device-auth`. Extended workspaces also support
`kiro-cli login` and `/login` inside `pi`. Run `bob` to review its terms, and save its API key on the settings page.
Instead of `kiro-cli login`, users with Kiro Pro or higher can save a Kiro API key on the settings page.
Claude Code uses the platform's Bedrock credentials for `bedrock-users`.

## How someone gets a persona

1. They sign in, and their groups come with them (from your SSO, or from `.env` on a local cluster).
2. They create their workspace. The rules are checked in order, and the **first one whose group they are in wins**. With no
   match they get `base`.
3. The workspace keeps that persona. Changing the rules or their groups later only affects new workspaces.

An admin can pick any persona when creating a workspace, and add extra workspaces with other personas under
**Advanced settings → New workspace**. The rules in force are listed there too, under **Persona rules**.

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
`QUARK8S_GROUPS`. So to get a workspace of your own with Pi, add the group **before** you create it:

```sh
QUARK8S_GROUPS=quark8s_users,quark8s_admins,quark8s_profile_engineering
```

To see what someone else would get, `just kind-as jane@example.com quark8s_profile_engineering` signs you in as them until
the next `just kind-up`.

## Add a persona on a local cluster

1. Copy a template. Its file name is the persona's name: lowercase letters, digits and `-`.
   ```sh
   cp k8s/workspaces/template-base.yaml k8s/workspaces/template-data.yaml
   ```
2. Edit the copy. The useful parts are under `containers:`:
   - `image`: one ending `/workspace/base@sha256:…` or `/workspace/agents@sha256:…` means this repo's image. Any other image
     must be pinned by digest, and the cluster must be able to pull it.
   - `env`: environment variables, as in `template-bedrock-users.yaml`.

   Leave `volumes` and `volumeMounts` alone, or workspaces can't move between personas. On a local cluster `metadata` and
   `resources` are filled in for you.
3. Optionally, give it network rules of its own in `egress-policy-data.yaml`, like `egress-policy-bedrock-users.yaml`.
4. Give it to a group, then run `just kind-up`:
   ```sh
   QUARK8S_PERSONAS=data_team=data,quark8s_profile_engineering=engineering
   ```

## Change or remove a persona on a local cluster

Edit or delete its template, run `just kind-up`, then `just kind-migrate` to update the workspaces already on it. A removed
persona's workspaces become `base`. Files in `/home/dev` are kept; anything running in the workspace stops.

Remove its rules from `QUARK8S_PERSONAS` too: `kind-up` refuses a rule for a persona that doesn't exist.

## Hosted on AWS

Here the rules are shared by everyone, so they are in git and reviewed, not in anyone's `.env`:

- **Rules:** `PERSONA_GROUPS` in [k8s/platform/workspace-gateway/deployment.yaml](../k8s/platform/workspace-gateway/deployment.yaml).
- **Who can sign in:** every group in a rule must also be in `allowed_groups` in
  [k8s/platform/oauth2-proxy/values.yaml](../k8s/platform/oauth2-proxy/values.yaml). A test checks this.
- **Who is an admin:** `ADMIN_GROUPS`, next to `PERSONA_GROUPS`.

Groups and their members are managed in your SSO, not in quark8s. **Admin → Groups** shows who was in what when they last
visited.

To add a persona, follow the local steps, and also give the template its own `metadata.name` (`workspace-<persona>-v1`), list
its files in [k8s/platform/workspace-gateway/kustomization.yaml](../k8s/platform/workspace-gateway/kustomization.yaml), and
add the template to `TEMPLATES` in [scripts/image-push.py](../scripts/image-push.py) so it gets new images. Then run
`just gateway-deploy`.

To move every workspace on one persona to another: `scripts/workspace.py migrate --assign OLD=NEW`.
