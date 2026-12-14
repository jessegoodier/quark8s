# github-credential-provider

Lets git and `gh` in a workspace act as the user without the token ever entering the sandbox. It is a
Substrate CredentialProvider (`FetchSecret`, `credprovider/`, vendored from v1.0.0) that atenet-egress calls when it
MITMs github.com / api.github.com. Infra: `infra/terraform/envs/eks-quark8s-1/github.tf`. Manifests:
`k8s/platform/github-credential-provider/`. Recipes: `github.just`.

```
actor: git (extraHeader Authorization: Basic placeholder) / gh (GH_TOKEN=placeholder -> Authorization: token placeholder)
  -> atenet-egress https rule (k8s/workspaces/egress-policy.yaml), replaceHeaders credentialUri
  -> FetchSecret(uri, actor SPIFFE ID) over mTLS -> github-credential-provider.agent-system:50051
  -> users table USER#<id> (KMS-decrypt; refresh if needed) -> header value -> github.com / api.github.com
```

| URI (`ate-secret://github.quark8s.internal/...`) | Policy prefix | Returned |
| :-- | :-- | :-- |
| `user-token/git-basic` (github.com) | `Basic ` | `base64("x-access-token:" + ghu_…)` |
| `user-token/api` (api.github.com) | `token ` | `ghu_…` |
| `bob/api-key` (api.us-east.bob.ibm.com) | `apikey ` | the user's Bob API key (`bob_ct`, saved by workspace-gateway's `/quark8s/bob`; same KMS key, context `purpose: bob-api-key`; decrypt only) |
| `kiro/api-key` (Kiro's hosts, `k8s/workspaces/egress-rules-kiro-api-key.yaml`) | `Bearer ` | the user's Kiro API key (`kiro_ct`, saved by workspace-gateway's `/quark8s/kiro`; context `purpose: kiro-api-key`; decrypt only). Only users who saved one have the rule. |
| `openrouter/api-key` (OpenRouter's hosts, `k8s/workspaces/egress-rules-openrouter.yaml`) | `Bearer ` | the user's OpenRouter API key (`openrouter_ct`, saved by workspace-gateway's `/quark8s/openrouter`; context `purpose: openrouter-api-key`; decrypt only). Only users who saved one have the rule. |
| `anthropic/api-key` (`api.anthropic.com`, `k8s/workspaces/egress-rules-anthropic.yaml`) | *(none, `x-api-key`)* | the user's Anthropic API key (`anthropic_ct`, saved by workspace-gateway's `/quark8s/anthropic`; context `purpose: anthropic-api-key`; decrypt only). Only users who saved one have the rule. |
| `openai/api-key` (`api.openai.com`, `k8s/workspaces/egress-rules-openai.yaml`) | `Bearer ` | the user's OpenAI API key (`openai_ct`, saved by workspace-gateway's `/quark8s/openai`; context `purpose: openai-api-key`; decrypt only). Only users who saved one have the rule. |

* **Caller.** TLS 1.3, servicedns serving cert (SAN `github-credential-provider.agent-system.svc`, which
  atenet-egress checks against the address in `--credential-provider`), client cert required, chained to the
  podidentity trust bundle and carrying `spiffe://cluster.local/ns/ate-system/sa/atenet-egress`. A NetworkPolicy also
  admits only atenet-egress pods.
* **User.** Only from the actor SPIFFE ID the gateway verified: `spiffe://substrate-actor.local/actor/u-<id>/<name>`
  → `<id>` (same rule as bedrock-finops-proxy). URIs never name a user. Other atespaces → `PermissionDenied`;
  unknown URI, user not connected, reauthorization needed, or no saved API key → `NotFound`. atenet-egress answers 403 for both.
  Store/KMS/GitHub trouble → `Unavailable` (503, retryable).
* **Storage.** Users table item `USER#<id>`, written first by workspace-gateway's `/github/callback`; attributes
  in `store.go`. `github_ct` is KMS `Encrypt` of `{"access_token","refresh_token"}` with the dedicated key
  `alias/eks-quark8s-1-github-tokens` and the encryption context `{purpose: github-user-token, user: <id>}`. Each request costs
  one consistent GetItem; the plaintext is cached per ciphertext, so KMS is called only after a change.
* **Refresh** (GitHub's single-use refresh tokens, docs/github-app.md). With < 30 min left, the token is still
  served and a refresh starts in the background. Only below 1 min does the request wait. One refresh per token
  version across replicas: a conditional `github_lease_until` lease (45 s) on `github_ver`. The refresh runs detached
  from the request and persists the new pair (`github_ver + 1`, conditional on the old version) before anyone uses it.
  The write is retried for the rest of the lease, and SIGTERM waits for it. A reconnect meanwhile bumps the version,
  so the refresh result is dropped. `bad_refresh_token` sets `github_status = reauth_required`. The user then
  reconnects at `/quark8s/github/connect`.
* **Logs** carry the user id, URI and outcome, never tokens or GitHub response bodies.

`just github-test` · `just github-provider-deploy` · `just github-status <user>`.
