# Turning on ID token enforcement

The gateway trusts `X-Forwarded-Email` from oauth2-proxy. Its NetworkPolicy admits only oauth2-proxy, and
`idtoken.go` can also require proof in the protocol: the user's OIDC ID token, which oauth2-proxy forwards as
`Authorization: Bearer`, must verify against the issuer's keys, name oauth2-proxy's client as audience, be unexpired
and carry the same email, and its groups claim (`OIDC_GROUPS_CLAIM`) must contain every group in `X-Forwarded-Groups`.
Until `ID_TOKEN_ENFORCE=true` that check only logs (shadow mode), so a pod that got past the NetworkPolicy could sign
in as anyone, and as an admin, by sending the headers. This page is how to turn it on without locking people
out.

## Why it would have broken before

oauth2-proxy forwards the ID token stored in the session. It replaces it only when it refreshes the session, on the
first request after `cookie_refresh`, which was 12h. Providers issue ID tokens for about 1 to 2 hours, so for most of a
working day the forwarded token was past its `exp`: a strict check would have refused nearly every request. The
fallback, `ID_TOKEN_EXPIRY_GRACE` of 12h or more, would have made expiry meaningless.

## What this change sets up

| Piece | Setting | Effect |
| :-- | :-- | :-- |
| oauth2-proxy `cookie_refresh` | `30m` (was `12h`) | oauth2-proxy refreshes the session, and with it the ID token, on the first request after 30 minutes, **before** it proxies that request (`storedSessionLoader.refreshSessionIfNeeded`, v7.15.6). A forwarded token is therefore at most 30 minutes old, inside any provider's lifetime of 1h or more. A refresh the issuer answers with `invalid_grant` (user disabled, session revoked) clears the session, so access ends within 30 minutes. |
| oauth2-proxy `cookie_expire` | `13h` (unchanged) | A session unused for a working day signs in again. Each refresh renews the cookie. |
| `ID_TOKEN_EXPIRY_GRACE` | `0` (unchanged) | `exp` is checked strictly. |
| Gateway, enforce mode | `reauthOnFailure` (idtoken.go) | If a token is expired anyway, a page load (GET or HEAD with `Sec-Fetch-Mode: navigate`) is sent to `/oauth2/start?rd=<same page>` for a fresh sign-in, at most once every 5 minutes per browser (cookie `t4_reauth`, never forwarded to the workspace). fetch, XHR and WebSocket requests get 401 because they can't follow a redirect to the identity provider; the page's next load signs in. Any other failure (no token, bad signature, wrong email, JWKS unreachable) gets a 401 page with a sign-in link. |
| kind | `ID_TOKEN_ENFORCE=false` pinned in `k8s/kind/base/gateway-patch.yaml` | dev-sso sends no ID token, so kind stays in shadow mode whatever the managed deployment sets. |

## Rollout

1. **Deploy with enforcement off.** Run `just oauth2-proxy` (the new `cookie_refresh`) and `just gateway-deploy`. Nothing
   changes for users; oauth2-proxy now refreshes sessions every 30 minutes of use.
2. **Collect a working day of evidence.** After at least 24 hours of normal use, run
   `just gateway-id-token-report` (or `since=72h`). It shows:
   - the reasons enforce mode would have refused a request. Want **none** for real users. `token expired` means
     refreshes are not renewing the ID token (see step 3). `no Authorization header` from a real user means a path
     bypasses oauth2-proxy. `forwarded groups are not in the token's groups claim` from a real user (the log line's
     `groups_not_in_token` names them) means oauth2-proxy found those groups somewhere other than the ID token, such
     as the userinfo endpoint, or `OIDC_GROUPS_CLAIM` differs from `oidc_groups_claim`: have the issuer put the groups
     in the ID token, or fix the setting.
   - the ID token lifetimes the issuer sets. Want all **over 1h**, at least twice `cookie_refresh`. If they are shorter,
     lower `cookie_refresh` to under half the lifetime and repeat this step.
   - the least remaining validity of a forwarded token. Want it **well above 0**.
   - oauth2-proxy's refresh outcomes. Want `Refreshing session` lines, and **no** `Session not refreshed` or
     `Fatal refresh error` lines.
3. **If refreshes don't renew the ID token:**
   - `Session not refreshed ... no refresh token available`: the issuer gives oauth2-proxy no refresh token. Enable
     the refresh-token grant on the OIDC client, or add `offline_access` to `scope` if the provider requires it, then
     repeat step 2.
   - Refreshes succeed but tokens still expire: the provider returns no new `id_token` on refresh, and oauth2-proxy
     keeps the old one. Configure the client to return one; the enforce-mode re-sign-in redirect is only a fallback.
   - `Fatal refresh error ... invalid_grant` for active users: the provider rotates refresh tokens and rejects reuse.
     oauth2-proxy's cookie session store has no lock, so two parallel requests from one browser can refresh with the
     same token. Move oauth2-proxy to its Redis session store (`session_store_type = "redis"`, which locks refreshes)
     or allow a reuse grace window at the provider, then repeat step 2.
4. **Enforce.** Set `ID_TOKEN_ENFORCE` to `"true"` in `k8s/platform/workspace-gateway/deployment.yaml` and run
   `just gateway-deploy`. Check the gateway logs for `id token check failed` with `enforce=true` for an hour. To back
   out, set it to `"false"` again and redeploy; nothing else depends on it.

The identity provider is assumed to be available. If it is down, refreshes fail without being fatal, so the session
keeps its old token, and enforce mode refuses requests once that token expires, at most about 30 minutes plus the
token's lifetime later. A new key the gateway hasn't cached is fetched once (go-oidc refetches the JWKS for an unknown
`kid`).
