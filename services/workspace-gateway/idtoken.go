package main

// Proof that X-Forwarded-Email really came from oauth2-proxy: oauth2-proxy forwards the user's OIDC ID token as
// `Authorization: Bearer <id_token>` (pass_authorization_header, k8s/platform/oauth2-proxy/values.yaml). The gateway
// verifies its signature against the issuer's JWKS, checks the client ID as the audience, and requires the token's
// email to match the header. Without this, the only thing stopping a forged header is the NetworkPolicy source check.
//
// Shadow mode (ID_TOKEN_ENFORCE unset/false) only logs failures. The token never reaches a log or an upstream
// (stripForwarded removes Authorization).

import (
	"context"
	"errors"
	"fmt"
	"html"
	"log/slog"
	"net/http"
	"net/url"
	"strings"
	"sync"
	"time"

	"github.com/coreos/go-oidc/v3/oidc"
)

// verifiedToken is what the policy needs from an ID token whose signature, issuer and audience already checked out.
type verifiedToken struct {
	Email            string
	IssuedAt, Expiry time.Time
}

// idTokenProblem is the whole allow/deny decision for one request; "" means allowed, anything else is the reason.
// Rules, in order (every one must hold, any doubt denies):
//  1. oauth2-proxy sent an email header (nothing to prove otherwise).
//  2. The request carries `Authorization: Bearer <token>` (oauth2-proxy always sets it, replacing a client's value).
//  3. verify accepts the token: the issuer's signature, the configured issuer, and the client ID as audience. A JWKS fetch failure lands here,
//     so it denies (fail closed).
//  4. The token has an email claim.
//  5. The token has not expired. oauth2-proxy refreshes the session, and with it the ID token, on the first request
//     after cookie_refresh (30m, k8s/platform/oauth2-proxy/values.yaml), before it proxies that request; so with
//     cookie_refresh shorter than the provider's ID token lifetime a forwarded token is never expired. Grace is how
//     long after expiry the gateway still accepts one (0 = strict, the default).
//  6. The token's email equals the header's, ignoring case and surrounding space.
//
// It is pure: the clock, the header values and the verification function come in as arguments.
func idTokenProblem(now time.Time, authHeader, forwardedEmail string, verify func(raw string) (verifiedToken, error),
	grace time.Duration) (string, verifiedToken) {
	if normalizeEmail(forwardedEmail) == "" {
		return "no forwarded email", verifiedToken{}
	}
	scheme, raw, ok := strings.Cut(authHeader, " ")
	raw = strings.TrimSpace(raw)
	switch {
	case authHeader == "":
		return "no Authorization header", verifiedToken{}
	case !ok || !strings.EqualFold(scheme, "Bearer") || raw == "" || strings.ContainsAny(raw, " \t"):
		return "Authorization header is not a Bearer token", verifiedToken{}
	}
	tok, err := verify(raw)
	if err != nil {
		return "token not verified: " + err.Error(), verifiedToken{}
	}
	switch {
	case normalizeEmail(tok.Email) == "":
		return "token has no email claim", tok
	case now.After(tok.Expiry.Add(grace)):
		return problemExpired, tok
	case normalizeEmail(tok.Email) != normalizeEmail(forwardedEmail):
		return "token email does not match the forwarded email", tok
	}
	return "", tok
}

// problemExpired is the one idTokenProblem reason a fresh sign-in fixes (see reauthOnFailure).
const problemExpired = "token expired"

// reauthOnFailure decides whether a request whose ID token failed (enforce mode) is sent through a fresh sign-in
// (oauth2-proxy's /oauth2/start) instead of getting the 401 page. Every rule must hold:
//  1. The token is only expired. A missing, forged, mismatched or unverifiable token is not fixed by signing in again,
//     so it gets the 401 page (which still offers a sign-in link).
//  2. It is a top-level page load (GET or HEAD with Sec-Fetch-Mode: navigate). fetch/XHR and WebSocket requests can't
//     follow a redirect to the identity provider; they get 401 and the page's next load signs in.
//  3. This browser was not sent to sign in within reauthWindow (reauthCookie): if the provider ever hands out a token
//     that fails again at once (clock skew, a misconfigured lifetime), the user sees the 401 page instead of a loop.
//
// It is pure: the reason and request facts come in as arguments.
func reauthOnFailure(problem, method, fetchMode string, recentlyReauthed bool) bool {
	return problem == problemExpired &&
		(method == http.MethodGet || method == http.MethodHead) && fetchMode == "navigate" &&
		!recentlyReauthed
}

const (
	reauthCookie = "t4_reauth"
	reauthWindow = 5 * time.Minute
)

// signInURL is oauth2-proxy's sign-in start, coming back to the request's own path and query. Only a single-slash
// local path is passed on (oauth2-proxy refuses others too); anything else comes back to /.
func signInURL(r *http.Request) string {
	back := r.URL.RequestURI()
	if !strings.HasPrefix(back, "/") || strings.HasPrefix(back, "//") || strings.HasPrefix(back, "/\\") {
		back = "/"
	}
	return "/oauth2/start?rd=" + url.QueryEscape(back)
}

// rejectIDToken answers a request whose ID token failed in enforce mode: a fresh sign-in when reauthOnFailure says so,
// otherwise the 401 page with a sign-in link.
func rejectIDToken(w http.ResponseWriter, r *http.Request, problem string) {
	_, err := r.Cookie(reauthCookie)
	if reauthOnFailure(problem, r.Method, r.Header.Get("Sec-Fetch-Mode"), err == nil) {
		http.SetCookie(w, &http.Cookie{Name: reauthCookie, Value: "1", Path: "/", MaxAge: int(reauthWindow.Seconds()),
			Secure: true, HttpOnly: true, SameSite: http.SameSiteLaxMode})
		http.Redirect(w, r, signInURL(r), http.StatusFound)
		return
	}
	shell(w, http.StatusUnauthorized, "Sign in again",
		`<p>Your sign-in could not be verified.</p><p><a class="btn" href="`+html.EscapeString(signInURL(r))+`">Sign in again</a></p>`)
}

// idTokenCheck applies idTokenProblem to requests and logs; enforce decides whether a problem blocks the request.
type idTokenCheck struct {
	verify  func(ctx context.Context, raw string) (*oidc.IDToken, error)
	enforce bool
	grace   time.Duration
	now     func() time.Time

	mu     sync.Mutex
	logged map[string]time.Time // log key -> last time logged, so a busy browser doesn't flood the log
}

// allow reports whether r may proceed, and the problem if its token failed. Shadow mode always says yes.
func (c *idTokenCheck) allow(r *http.Request, email string) (bool, string) {
	now := c.now()
	problem, tok := idTokenProblem(now, r.Header.Get("Authorization"), email, func(raw string) (verifiedToken, error) {
		t, err := c.verify(r.Context(), raw)
		if err != nil {
			return verifiedToken{}, err
		}
		var claims struct {
			Email string `json:"email"`
		}
		if err := t.Claims(&claims); err != nil {
			return verifiedToken{}, errors.New("claims unreadable")
		}
		return verifiedToken{Email: claims.Email, IssuedAt: t.IssuedAt, Expiry: t.Expiry}, nil
	}, c.grace)
	if problem == "" {
		// Measures the issuer's token lifetime and how old the forwarded token gets (see ID_TOKEN_ENFORCE in deployment.yaml).
		if c.once("ok|"+normalizeEmail(email), time.Hour, now) {
			slog.Info("id token ok", "email", email, "lifetime", tok.Expiry.Sub(tok.IssuedAt).String(),
				"age", now.Sub(tok.IssuedAt).Round(time.Second).String(), "remaining", tok.Expiry.Sub(now).Round(time.Second).String())
		}
		return true, ""
	}
	if c.once("bad|"+email+"|"+problem, time.Minute, now) {
		slog.Warn("id token check failed", "reason", problem, "email", email, "enforce", c.enforce)
	}
	return !c.enforce, problem
}

// once is true at most once per key per every. The map is reset when it grows past 4096 keys (forged emails).
func (c *idTokenCheck) once(key string, every time.Duration, now time.Time) bool {
	c.mu.Lock()
	defer c.mu.Unlock()
	if len(c.logged) > 4096 {
		c.logged = map[string]time.Time{}
	}
	if last, ok := c.logged[key]; ok && now.Sub(last) < every {
		return false
	}
	c.logged[key] = now
	return true
}

// discoveringVerifier verifies against the issuer's JWKS, found by OIDC discovery on first use and retried every
// 30s after a failure. Startup never depends on the OIDC issuer; until discovery works every token is unverifiable.
type discoveringVerifier struct {
	issuer, clientID string
	now              func() time.Time

	mu      sync.Mutex
	v       *oidc.IDTokenVerifier
	retryAt time.Time
}

func (d *discoveringVerifier) verify(ctx context.Context, raw string) (*oidc.IDToken, error) {
	d.mu.Lock()
	if d.v == nil {
		if d.now().Before(d.retryAt) {
			d.mu.Unlock()
			return nil, errors.New("oidc discovery unavailable, retrying shortly")
		}
		// The client carries the timeout and is what the key set keeps for later JWKS refetches (go-oidc uses the
		// context only as a bag of values).
		dctx := oidc.ClientContext(context.Background(), &http.Client{Timeout: 10 * time.Second})
		p, err := oidc.NewProvider(dctx, d.issuer)
		if err != nil {
			d.retryAt = d.now().Add(30 * time.Second)
			d.mu.Unlock()
			return nil, fmt.Errorf("oidc discovery: %w", err)
		}
		// SkipExpiryCheck: idTokenProblem checks exp itself, with the grace period.
		// go-oidc limits discovered signing algorithms to the asymmetric algorithms it supports
		// (supportedAlgorithms in go-oidc's oidc.go), so a token signed with the client secret or unsigned is refused.
		d.v = p.VerifierContext(dctx, &oidc.Config{ClientID: d.clientID, SkipExpiryCheck: true})
	}
	v := d.v
	d.mu.Unlock()
	return v.Verify(ctx, raw)
}

// idTokenCheckFromEnv reads OIDC_ISSUER_URL, OIDC_CLIENT_ID (the oauth2-proxy client; both required),
// ID_TOKEN_ENFORCE (default false: shadow mode) and ID_TOKEN_EXPIRY_GRACE (default 0).
func idTokenCheckFromEnv() (*idTokenCheck, error) {
	issuer, client := env("OIDC_ISSUER_URL", ""), env("OIDC_CLIENT_ID", "")
	if issuer == "" || client == "" {
		return nil, errors.New("OIDC_ISSUER_URL and OIDC_CLIENT_ID are required")
	}
	enforce := false
	switch v := env("ID_TOKEN_ENFORCE", "false"); v {
	case "true":
		enforce = true
	case "false":
	default:
		return nil, errors.New("ID_TOKEN_ENFORCE must be true or false")
	}
	grace, err := time.ParseDuration(env("ID_TOKEN_EXPIRY_GRACE", "0"))
	if err != nil || grace < 0 {
		return nil, errors.New("bad ID_TOKEN_EXPIRY_GRACE")
	}
	dv := &discoveringVerifier{issuer: issuer, clientID: client, now: time.Now}
	return &idTokenCheck{verify: dv.verify, enforce: enforce, grace: grace, now: time.Now, logged: map[string]time.Time{}}, nil
}
