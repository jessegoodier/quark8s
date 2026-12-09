# GitHub App for agent workspaces

quark8s uses one GitHub App with **user access tokens** (user-to-server). Workspaces act as the user who authorized the app, limited to the overlap of the app's permissions, the repositories it is installed on, and that user's own access. Setup tooling: [`scripts/github_app_setup.py`](../scripts/github_app_setup.py).

The app is **public**: it can be installed on any GitHub account or organization, and no list of them is configured anywhere. Any account can own it. Public means anyone who finds the app's page can install it on *their* account. That gives them no access to quark8s (which has its own sign-in) and gives quark8s's users nothing they couldn't already reach. Register it with `--private` to allow only the owning account.

## Local kind cluster

```bash
just kind-github-app my-quark8s   # the name must be unique on GitHub; opens a browser, click Create GitHub App
just kind-up                       # turns GitHub on
```

Then, on `/quark8s/settings`: **Install GitHub App** (pick an account or org and its repositories; repeat for more), and **Connect GitHub**.

If you open quark8s at another address too, pass it (or set `QUARK8S_URL` in `.env`). With Tailscale:

```bash
just kind-github-app my-quark8s https://host.tailnet.ts.net:8443
```

For a `*.ts.net` address, the registration page is also served at `https://<this machine>.ts.net:8765` while the command waits, so the browser can be on any device in your tailnet. If it is on another machine without Tailscale, pass a third argument: an HTTPS address that reaches `localhost:8765` on this one.

The OAuth client (id and secret) is stored in `~/.config/quark8s/github-app.json`, readable only by you. The private key is not kept: nothing here uses it, and GitHub can generate another.

## Hosted: prerequisites

- To own the app with an organization (`--org`), an **org owner** (or a member with the "GitHub App manager" role) must click *Create GitHub App*. Without `--org` your own account owns it.
- `uv` installed, plus AWS credentials in the `default` profile (or pass `--profile`) that can `secretsmanager:CreateSecret`, `PutSecretValue` and `DescribeSecret` in `us-east-1`.
- A browser on the machine running the script (it serves one page on `localhost:8765`; change it with `--port`), or `--redirect-base` with an HTTPS address that reaches that port.
- The platform's public URLs (`--public-url URL [URL ...]`, first = homepage). One app serves every environment, with one OAuth callback per URL. Callback URLs can also be edited later under *App settings → Identifying and authorizing users → Callback URL*.

## Hosted: run it

```bash
# 1. Inspect what will be registered (no network)
./scripts/github_app_setup.py manifest --public-url https://quark8s.example.com

# 2. Register (browser). Stores the credentials in Secrets Manager.
./scripts/github_app_setup.py create --public-url https://quark8s.example.com

# 3. Install it on an account or org (repeat for each)
./scripts/github_app_setup.py install-url

# 4. Verify: app JWT works, and where it is installed
./scripts/github_app_setup.py check

# Offline sanity test of manifest building and JWT minting
./scripts/github_app_setup.py selftest
```

`create` follows the [manifest flow](https://docs.github.com/en/apps/sharing-github-apps/registering-a-github-app-from-a-manifest):

1. The script starts an HTTP server on `127.0.0.1` and opens the browser.
2. The local page auto-submits the manifest to `https://github.com/settings/apps/new?state=<random>` (with `--org`, `https://github.com/organizations/<org>/settings/apps/new`).
3. The owner reviews and clicks **Create GitHub App**. GitHub redirects to `http://localhost:8765/callback?code=…&state=…`. The script checks `state`.
4. The script calls `POST /app-manifests/{code}/conversions` (the code is single-use, and all steps must finish within one hour).
5. The result is written as one JSON secret and nothing else: nothing is printed, nothing goes to disk.

Secret `agent-platform/github-app` (us-east-1) fields: `app_id`, `slug`, `name`, `html_url`, `org`, `client_id`, `client_secret`, `private_key_pem`. If the secret already exists, `create` refuses unless `--force`, which adds a new secret version.

## Manifest

| Setting                         | Value                                                     | Reason                                                                          |
| :------------------------------ | :-------------------------------------------------------- | :------------------------------------------------------------------------------ |
| `public`                        | `true` (`--private`: `false`)                             | Installable on any account or org.                                              |
| `request_oauth_on_install`      | `false`                                                   | Users authorize through the platform's own flow, not at install time.           |
| User-to-server token expiration | **on**                                                    | Not a manifest field. It is the default for new apps; see "Token expiry" below. |
| `callback_urls`                 | `<public-url>/github/callback` for each URL (stage, prod) | OAuth redirect of `workspace-gateway`. Editable later.                          |
| `setup_url`                     | optional (`--setup-url`)                                  | Redirect after installation.                                                    |

### Permissions (repository-level only; no organization or account permissions)

| Permission      | Level | Why the agents need it                                                                                                                                                                                                                            |
| :-------------- | :---- | :------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `metadata`      | read  | Mandatory for every app. Repo listing and basic info.                                                                                                                                                                                             |
| `contents`      | write | Clone/fetch and push branches and commits over HTTPS.                                                                                                                                                                                             |
| `pull_requests` | write | Open, update and comment on PRs; read review comments.                                                                                                                                                                                            |
| `issues`        | write | Read and comment on issues. PR comments also use the issues API, and agents get tasks from issues.                                                                                                                                                |
| `workflows`     | write | GitHub rejects any push that touches `.github/workflows/*` without it. Without it, agents fail on CI-config changes. It is sensitive: an agent can change what CI runs and which secrets it uses. Rely on branch protection and required reviews. |
| `checks`        | read  | Read check runs and annotations for a PR to fix failures.                                                                                                                                                                                         |
| `actions`       | read  | Read workflow runs, job logs and artifacts. Read-only, so agents cannot re-run or dispatch workflows.                                                                                                                                             |
| `statuses`      | read  | Read commit statuses from CI systems that don't use check runs.                                                                                                                                                                                   |

Deliberately **not** requested: `administration`, `secrets`, `variables`, `environments`, `deployments`, `packages`, `members` and everything at org level. Adding a permission later makes GitHub ask every installation owner (and re-prompt users) to accept the upgrade.

## Installing and choosing repositories

Install it on any account or org (the settings page's **Install GitHub App** button, or `install-url`). An org owner must approve if a non-owner starts it.

- **Start with "Only select repositories"** (a pilot set), not "All repositories". Even with user tokens, the installation sets the ceiling: a user's token can only reach repos where the app is installed *and* the user has access. A narrow install limits blast radius while the platform is new.
- Widen later in *Org settings → GitHub Apps → Configure*. `check` lists the current repos.
- Because the app can push to `.github/workflows` (see `workflows` above), exclude repos where agent-written CI changes aren't acceptable, or protect their default branches.

## SAML SSO

If an org (or its enterprise) enforces SAML SSO, GitHub says a user must have **an active SSO session each time they authorize a GitHub App**. Without one, the app is blocked from the org. A session can be started via `https://github.com/orgs/<org>/sso`. Consequences for the platform:

- After connecting, `workspace-gateway` names the orgs SSO blocked and links their sign-in. If org repos return 404 or 403 right after authorizing, this is the first thing to check.
- Apps authorized before SSO was enabled must be re-authorized.
- GitHub's docs do not specify how long an already-issued user token survives after the SSO session expires; verify this behavior with your organization's SAML settings.

## How users authorize later

The platform runs a standard GitHub App web-application flow, using `client_id` and `client_secret` from the secret:

1. Redirect the user to `https://github.com/login/oauth/authorize?client_id=<client_id>&redirect_uri=<public-url>/github/callback&state=<csrf>`.
2. GitHub redirects back with `code`. The gateway posts `client_id`, `client_secret`, `code` and `redirect_uri` to `https://github.com/login/oauth/access_token`.
3. The response has `access_token` (`ghu_…`, 8 h) and `refresh_token` (`ghr_…`, 6 months). Store them in DynamoDB, KMS-encrypted.

Do not send a `scope`; user-to-server token permissions come from the app and the user, not OAuth scopes.

Implemented in `services/workspace-gateway/github.go` (users open `/quark8s/github/connect`
once) and `services/github-credential-provider` (injection through the egress gateway, refresh rotation).

### Token expiry and refresh-token rotation

User-to-server token expiration is **on by default for new apps**, and the manifest doesn't change it. Access tokens last 8 hours (`expires_in: 28800`). Refresh tokens last 6 months (`15897600`).

Refresh with `POST https://github.com/login/oauth/access_token` (`client_id`, `client_secret`, `grant_type=refresh_token`, `refresh_token`). **Refresh tokens are single-use.** Each refresh returns a new access token *and* a new refresh token, and the old pair stops working. So:

- Persist the new refresh token *before* handing out the new access token, and serialize refreshes per user (conditional write in DynamoDB). Two concurrent refreshes will invalidate one of them.
- If a refresh token lapses (6 months idle) or is lost, the user must authorize again.
- To confirm the setting: *App settings → Optional features → User-to-server token expiration* should say "Opt-out" is available (i.e. currently opted in).

## Rotating the private key

The private key signs the app JWT, which is only needed for `check`, install-level lookups and token administration. Workspaces use user tokens. Up to 25 keys can exist, which allows rotation without downtime:

1. *Org settings → Developer settings → GitHub Apps → Edit → Credentials → Key pairs → New key*. A PEM downloads. Put it straight into the secret. Don't keep the file: delete it as soon as it is uploaded.
2. Update the secret's `private_key_pem` without printing it:
   ```bash
   aws --profile default --region us-east-1 secretsmanager put-secret-value \
     --secret-id agent-platform/github-app \
     --secret-string "$(jq -c --rawfile k ~/Downloads/new-key.pem '.private_key_pem=$k' \
        <(aws --profile default --region us-east-1 secretsmanager get-secret-value \
          --secret-id agent-platform/github-app --query SecretString --output text))"
   shred -u ~/Downloads/new-key.pem 2>/dev/null || rm -P ~/Downloads/new-key.pem
   ```
3. Run `./scripts/github_app_setup.py check` to confirm the new key works.
4. Delete the old key in the same *Key pairs* page. (GitHub won't let you delete the last key.) Compare fingerprints with `openssl rsa -in key.pem -pubout -outform DER | openssl sha256 -binary | openssl base64` if unsure which is which.

To rotate the **client secret**: *Credentials → Client secrets → Generate*, update `client_secret` in the secret the same way, redeploy `workspace-gateway`, then delete the old one. Existing user tokens remain valid.

## Deleting the app

*Org settings → Developer settings → GitHub Apps → Edit → Advanced → Delete GitHub App*. This is irreversible: it uninstalls the app everywhere, and every issued user token and refresh token stops working. Afterwards delete the secret (default is a 30-day recovery window):

```bash
aws --profile default --region us-east-1 secretsmanager delete-secret --secret-id agent-platform/github-app
```

Then purge the users' tokens from DynamoDB. Re-registering produces a new app id, client id and secrets, so every user must authorize again.
