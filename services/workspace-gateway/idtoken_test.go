package main

import (
	"context"
	"crypto"
	"crypto/rand"
	"crypto/rsa"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/coreos/go-oidc/v3/oidc"
	"github.com/go-jose/go-jose/v4"
)

const (
	testIssuer   = "https://login.example.test/oidc/endpoint/default"
	testClientID = "quark8s-client"
	// Not oauth2-proxy's default ("groups"), so a test fails if the configured claim name is ignored.
	testGroupsClaim = "group_claims"
)

type testSigner struct{ key *rsa.PrivateKey }

func newTestSigner(t *testing.T) testSigner {
	t.Helper()
	key, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatal(err)
	}
	return testSigner{key}
}

func (s testSigner) sign(t *testing.T, claims map[string]any) string {
	t.Helper()
	sg, err := jose.NewSigner(jose.SigningKey{Algorithm: jose.RS256, Key: s.key},
		(&jose.SignerOptions{}).WithType("JWT").WithHeader("kid", "k1"))
	if err != nil {
		t.Fatal(err)
	}
	b, _ := json.Marshal(claims)
	obj, err := sg.Sign(b)
	if err != nil {
		t.Fatal(err)
	}
	tok, _ := obj.CompactSerialize()
	return tok
}

// claims is a valid OIDC ID token for jane@example.org, in quark8s_users and quark8s_admins, minted at now, good for an
// hour.
func claims(now time.Time, mut func(map[string]any)) map[string]any {
	c := map[string]any{"iss": testIssuer, "aud": testClientID, "sub": "u1", "email": "jane@example.org",
		testGroupsClaim: []string{"quark8s_users", "quark8s_admins"}, "iat": now.Unix(), "exp": now.Add(time.Hour).Unix()}
	if mut != nil {
		mut(c)
	}
	return c
}

func (s testSigner) verifier() *oidc.IDTokenVerifier {
	return oidc.NewVerifier(testIssuer, &oidc.StaticKeySet{PublicKeys: []crypto.PublicKey{&s.key.PublicKey}},
		&oidc.Config{ClientID: testClientID, SkipExpiryCheck: true})
}

// check is an idTokenCheck on a fixed clock; the verifier is the same one discoveringVerifier builds.
func (s testSigner) check(enforce bool, grace time.Duration, now time.Time) *idTokenCheck {
	v := s.verifier()
	return &idTokenCheck{verify: v.Verify, enforce: enforce, grace: grace, groupsClaim: testGroupsClaim,
		now: func() time.Time { return now }, logged: map[string]time.Time{}}
}

func TestIDTokenProblem(t *testing.T) {
	now := time.Now().Truncate(time.Second)
	good := newTestSigner(t)
	other := newTestSigner(t) // a key outside the issuer's JWKS
	bearer := func(tok string) string { return "Bearer " + tok }
	cases := []struct {
		name, header, email string
		grace               time.Duration
		want                string // substring of the problem; "" = allowed
		groups              []string
	}{
		{"valid", bearer(good.sign(t, claims(now, nil))), "jane@example.org", 0, "", nil},
		{"email case and space differ", bearer(good.sign(t, claims(now, nil))), " Jane@example.org ", 0, "", nil},
		{"lowercase bearer scheme", "bearer " + good.sign(t, claims(now, nil)), "jane@example.org", 0, "", nil},
		{"missing header", "", "jane@example.org", 0, "no Authorization header", nil},
		{"basic auth instead", "Basic dXNlcjpwdw==", "jane@example.org", 0, "not a Bearer token", nil},
		{"bearer with nothing", "Bearer ", "jane@example.org", 0, "not a Bearer token", nil},
		{"bearer with two words", "Bearer a b", "jane@example.org", 0, "not a Bearer token", nil},
		{"malformed token", "Bearer not.a.jwt", "jane@example.org", 0, "token not verified", nil},
		{"bad signature", bearer(other.sign(t, claims(now, nil))), "jane@example.org", 0, "token not verified", nil},
		{"wrong issuer", bearer(good.sign(t, claims(now, func(c map[string]any) { c["iss"] = "https://evil.test" }))), "jane@example.org", 0, "token not verified", nil},
		{"wrong audience", bearer(good.sign(t, claims(now, func(c map[string]any) { c["aud"] = "someone-else" }))), "jane@example.org", 0, "token not verified", nil},
		{"expired", bearer(good.sign(t, claims(now.Add(-2*time.Hour), nil))), "jane@example.org", 0, "token expired", nil},
		{"expired but inside grace", bearer(good.sign(t, claims(now.Add(-2*time.Hour), nil))), "jane@example.org", 2 * time.Hour, "", nil},
		{"expired beyond grace", bearer(good.sign(t, claims(now.Add(-4*time.Hour), nil))), "jane@example.org", 2 * time.Hour, "token expired", nil},
		{"email mismatch", bearer(good.sign(t, claims(now, nil))), "admin@example.org", 0, "does not match", nil},
		{"token without email", bearer(good.sign(t, claims(now, func(c map[string]any) { delete(c, "email") }))), "jane@example.org", 0, "no email claim", nil},
		{"no forwarded email", bearer(good.sign(t, claims(now, nil))), "  ", 0, "no forwarded email", nil},
		// Rule 7: forwarded groups must be in the token's groups claim.
		{"groups match the token", bearer(good.sign(t, claims(now, nil))), "jane@example.org", 0, "", []string{"quark8s_admins,quark8s_users"}},
		{"groups split over header values", bearer(good.sign(t, claims(now, nil))), "jane@example.org", 0, "", []string{"quark8s_users", " quark8s_admins "}},
		{"fewer groups than the token", bearer(good.sign(t, claims(now, nil))), "jane@example.org", 0, "", []string{"quark8s_users"}},
		{"no groups header", bearer(good.sign(t, claims(now, nil))), "jane@example.org", 0, "", nil},
		{"empty groups header", bearer(good.sign(t, claims(now, nil))), "jane@example.org", 0, "", []string{" , "}},
		{"admin added to the header", bearer(good.sign(t, claims(now, func(c map[string]any) { c[testGroupsClaim] = []string{"quark8s_users"} }))),
			"jane@example.org", 0, "not in the token's groups", []string{"quark8s_users,quark8s_admins"}},
		{"group differs in case", bearer(good.sign(t, claims(now, nil))), "jane@example.org", 0, "not in the token's groups", []string{"QUARK8S_ADMINS"}},
		{"token without groups claim", bearer(good.sign(t, claims(now, func(c map[string]any) { delete(c, testGroupsClaim) }))),
			"jane@example.org", 0, "not in the token's groups", []string{"quark8s_users"}},
		{"token without groups claim, no header", bearer(good.sign(t, claims(now, func(c map[string]any) { delete(c, testGroupsClaim) }))),
			"jane@example.org", 0, "", nil},
		{"groups only in the default claim name", bearer(good.sign(t, claims(now, func(c map[string]any) {
			c["groups"] = c[testGroupsClaim]
			delete(c, testGroupsClaim)
		}))), "jane@example.org", 0, "not in the token's groups", []string{"quark8s_users"}},
		{"groups claim is one string", bearer(good.sign(t, claims(now, func(c map[string]any) { c[testGroupsClaim] = "quark8s_users" }))),
			"jane@example.org", 0, "", []string{"quark8s_users"}},
		{"groups claim is one string, header adds admin", bearer(good.sign(t, claims(now, func(c map[string]any) { c[testGroupsClaim] = "quark8s_users" }))),
			"jane@example.org", 0, "not in the token's groups", []string{"quark8s_users,quark8s_admins"}},
		{"groups claim of another shape", bearer(good.sign(t, claims(now, func(c map[string]any) { c[testGroupsClaim] = map[string]any{"a": 1} }))),
			"jane@example.org", 0, "groups claim is not", nil},
		{"email claim not a string", bearer(good.sign(t, claims(now, func(c map[string]any) { c["email"] = 7 }))),
			"jane@example.org", 0, "email claim is not a string", nil},
	}
	c := good.check(true, 0, now)
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			c.grace = tc.grace
			r := httptest.NewRequest(http.MethodGet, "/", nil)
			if tc.header != "" {
				r.Header.Set("Authorization", tc.header)
			}
			got, problem := c.allow(r, tc.email, tc.groups)
			if want := tc.want == ""; got != want || !strings.Contains(problem, tc.want) {
				t.Fatalf("allow = %v (%q), want %v (%q)", got, problem, want, tc.want)
			}
		})
	}
}

// The reason strings are part of the policy's contract, so check them on the pure function too.
func TestIDTokenProblemReasons(t *testing.T) {
	now := time.Now()
	ok := func(string) (verifiedToken, error) {
		return verifiedToken{Email: "jane@example.org", IssuedAt: now, Expiry: now.Add(time.Hour)}, nil
	}
	if p, _ := idTokenProblem(now, "Bearer x", "jane@example.org", nil, ok, 0); p != "" {
		t.Errorf("valid: %q", p)
	}
	if p, _ := idTokenProblem(now.Add(time.Hour+time.Second), "Bearer x", "jane@example.org", nil, ok, 0); p != "token expired" {
		t.Errorf("expired: %q", p)
	}
	if p, _ := idTokenProblem(now, "Bearer x", "mallory@example.org", nil, ok, 0); p != "token email does not match the forwarded email" {
		t.Errorf("mismatch: %q", p)
	}
	if p, _ := idTokenProblem(now, "Bearer x", "jane@example.org", []string{"quark8s_admins"}, ok, 0); p != "forwarded groups are not in the token's groups claim" {
		t.Errorf("groups: %q", p)
	}
}

func TestIDTokenShadowAndEnforce(t *testing.T) {
	now := time.Now()
	s := newTestSigner(t)
	bad := httptest.NewRequest(http.MethodGet, "/", nil) // no Authorization
	if ok, problem := s.check(false, 0, now).allow(bad, "jane@example.org", nil); !ok || problem == "" {
		t.Errorf("shadow mode must let a failing request through and still name the problem: %v %q", ok, problem)
	}
	if ok, problem := s.check(true, 0, now).allow(bad, "jane@example.org", nil); ok || problem != "no Authorization header" {
		t.Errorf("enforce mode must block it: %v %q", ok, problem)
	}
}

// With the verifier unable to fetch keys, enforce mode denies (fail closed) and shadow mode lets through.
func TestIDTokenFailsClosedWithoutJWKS(t *testing.T) {
	down := httptest.NewServer(http.NotFoundHandler()) // no discovery document
	defer down.Close()
	now := time.Now()
	dv := &discoveringVerifier{issuer: down.URL, clientID: testClientID, now: func() time.Time { return now }}
	r := httptest.NewRequest(http.MethodGet, "/", nil)
	r.Header.Set("Authorization", "Bearer abc.def.ghi")
	for _, enforce := range []bool{true, false} {
		c := &idTokenCheck{verify: dv.verify, enforce: enforce, now: func() time.Time { return now }, logged: map[string]time.Time{}}
		if got, _ := c.allow(r, "jane@example.org", nil); got == enforce {
			t.Errorf("enforce=%v allow=%v", enforce, got)
		}
	}
	// the failed discovery is not retried on every request
	if _, err := dv.verify(context.Background(), "x"); err == nil || !strings.Contains(err.Error(), "retrying") {
		t.Errorf("want backoff error, got %v", err)
	}
}

// discoveringVerifier finds the keys through the issuer's discovery document.
func TestDiscoveringVerifier(t *testing.T) {
	s := newTestSigner(t)
	var srv *httptest.Server
	srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/.well-known/openid-configuration":
			_ = json.NewEncoder(w).Encode(map[string]any{"issuer": srv.URL, "jwks_uri": srv.URL + "/jwks",
				"authorization_endpoint": srv.URL + "/auth", "token_endpoint": srv.URL + "/token", "id_token_signing_alg_values_supported": []string{"RS256"}})
		case "/jwks":
			_ = json.NewEncoder(w).Encode(jose.JSONWebKeySet{Keys: []jose.JSONWebKey{{Key: &s.key.PublicKey, KeyID: "k1", Algorithm: "RS256", Use: "sig"}}})
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()
	dv := &discoveringVerifier{issuer: srv.URL, clientID: testClientID, now: time.Now}
	now := time.Now()
	tok := s.sign(t, claims(now, func(c map[string]any) { c["iss"] = srv.URL }))
	if _, err := dv.verify(context.Background(), tok); err != nil {
		t.Fatalf("valid token: %v", err)
	}
	if _, err := dv.verify(context.Background(), newTestSigner(t).sign(t, claims(now, func(c map[string]any) { c["iss"] = srv.URL }))); err == nil {
		t.Error("token signed by another key accepted")
	}
}

func TestIDTokenCheckFromEnv(t *testing.T) {
	for _, tc := range []struct {
		name string
		env  map[string]string
		bad  bool
	}{
		{"missing client id", map[string]string{"OIDC_ISSUER_URL": testIssuer}, true},
		{"missing issuer", map[string]string{"OIDC_CLIENT_ID": "c"}, true},
		{"bad enforce", map[string]string{"OIDC_ISSUER_URL": testIssuer, "OIDC_CLIENT_ID": "c", "ID_TOKEN_ENFORCE": "yes"}, true},
		{"negative grace", map[string]string{"OIDC_ISSUER_URL": testIssuer, "OIDC_CLIENT_ID": "c", "ID_TOKEN_EXPIRY_GRACE": "-1h"}, true},
		{"shadow by default", map[string]string{"OIDC_ISSUER_URL": testIssuer, "OIDC_CLIENT_ID": "c"}, false},
		{"blank groups claim", map[string]string{"OIDC_ISSUER_URL": testIssuer, "OIDC_CLIENT_ID": "c", "OIDC_GROUPS_CLAIM": " "}, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			for _, k := range []string{"OIDC_ISSUER_URL", "OIDC_CLIENT_ID", "OIDC_GROUPS_CLAIM", "ID_TOKEN_ENFORCE", "ID_TOKEN_EXPIRY_GRACE"} {
				t.Setenv(k, tc.env[k])
			}
			c, err := idTokenCheckFromEnv()
			if (err != nil) != tc.bad {
				t.Fatalf("err = %v", err)
			}
			if err == nil && c.enforce {
				t.Error("must default to shadow mode")
			}
			if err == nil && c.groupsClaim != "groups" {
				t.Errorf("groups claim = %q, want oauth2-proxy's default \"groups\"", c.groupsClaim)
			}
		})
	}
}

// The ID token must never reach a workspace, on any proxy path.
func TestAuthorizationNotForwarded(t *testing.T) {
	h := http.Header{}
	h.Set("Authorization", "Bearer secret.id.token")
	h.Set("X-Auth-Request-Access-Token", "at")
	h.Set("x-auth-request-email", "jane@example.org")
	h.Set("X-Forwarded-Access-Token", "at")
	h.Set("X-Forwarded-Id-Token", "id")
	h.Set("X-Request-Id", "keep")
	stripForwarded(h)
	for k, v := range h {
		if k != "X-Request-Id" {
			t.Errorf("header %s=%v survived", k, v)
		}
	}
	if h.Get("X-Request-Id") != "keep" {
		t.Error("unrelated header dropped")
	}
}

func TestWorkspaceProxyStripsAuthorization(t *testing.T) {
	var seen http.Header
	gw := startStack(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		seen = r.Header.Clone()
		_, _ = w.Write([]byte("quark"))
	}))
	resp, _ := get(t, gw.URL+"/some/path", map[string]string{"X-Forwarded-Email": "admin@example.com",
		"Authorization": "Bearer secret.id.token", "X-Auth-Request-Email": "x",
		"Cookie": noticeCookie + "=" + noticeVersion})
	if resp.StatusCode != http.StatusOK || seen == nil {
		t.Fatalf("not proxied: %d", resp.StatusCode)
	}
	if seen.Get("Authorization") != "" || seen.Get("X-Auth-Request-Email") != "" {
		t.Errorf("workspace saw %v", seen)
	}
}

// The gateway itself rejects (enforce) or tolerates (shadow) a missing token in front of the real handler.
func TestGatewayServeHTTPIDToken(t *testing.T) {
	now := time.Now()
	s := newTestSigner(t)
	usersOnly := "Bearer " + s.sign(t, claims(now, func(c map[string]any) { c[testGroupsClaim] = []string{"quark8s_users"} }))
	for _, tc := range []struct {
		enforce bool
		auth    string
		path    string
		want    int
		groups  string // X-Forwarded-Groups; "" = not sent
	}{
		{true, "", "/quark8s/healthz", http.StatusOK, ""}, // probes carry no token
		{true, "", "/_gateway/healthz", http.StatusOK, ""},
		{true, "", "/", http.StatusUnauthorized, ""},
		{true, "Bearer " + s.sign(t, claims(now, nil)), "/quark8s/settings", http.StatusOK, ""},
		{true, "Bearer " + s.sign(t, claims(now, nil)), "/quark8s/settings", http.StatusOK, "quark8s_users,quark8s_admins"},
		{true, usersOnly, "/quark8s/settings", http.StatusOK, "quark8s_users"},
		{true, usersOnly, "/quark8s/settings", http.StatusUnauthorized, "quark8s_users,quark8s_admins"}, // forged admin
		{false, usersOnly, "/quark8s/settings", http.StatusOK, "quark8s_users,quark8s_admins"},          // shadow: logged only
		{false, "", "/quark8s/settings", http.StatusOK, ""},
	} {
		g := newGateway("X-Forwarded-Email", newMemRegistry(map[string]string{"jane@example.org": "jane"}), &fakeProv{}, 8080, nil)
		g.idToken = s.check(tc.enforce, 0, now)
		r := httptest.NewRequest(http.MethodGet, tc.path, nil)
		r.Header.Set("X-Forwarded-Email", "jane@example.org")
		if tc.auth != "" {
			r.Header.Set("Authorization", tc.auth)
		}
		if tc.groups != "" {
			r.Header.Set("X-Forwarded-Groups", tc.groups)
		}
		w := httptest.NewRecorder()
		g.ServeHTTP(w, r)
		if w.Code != tc.want {
			t.Errorf("enforce=%v auth=%v path=%s groups=%q: %d, want %d", tc.enforce, tc.auth != "", tc.path, tc.groups, w.Code, tc.want)
		}
	}
}

// Every allow/deny boundary of the re-sign-in policy: only an expired token on a top-level GET/HEAD navigation, and
// only once per reauthWindow.
func TestReauthOnFailure(t *testing.T) {
	for _, tc := range []struct {
		problem, method, mode string
		recent                bool
		want                  bool
	}{
		{problemExpired, http.MethodGet, "navigate", false, true},
		{problemExpired, http.MethodHead, "navigate", false, true},
		{problemExpired, http.MethodGet, "navigate", true, false},   // loop guard
		{problemExpired, http.MethodPost, "navigate", false, false}, // a form post would lose its body
		{problemExpired, http.MethodGet, "cors", false, false},      // fetch/XHR can't follow the IdP redirect
		{problemExpired, http.MethodGet, "websocket", false, false},
		{problemExpired, http.MethodGet, "", false, false}, // no Sec-Fetch-Mode: not known to be a page load
		{"no Authorization header", http.MethodGet, "navigate", false, false},
		{"token email does not match the forwarded email", http.MethodGet, "navigate", false, false},
		{"token not verified: oidc discovery unavailable, retrying shortly", http.MethodGet, "navigate", false, false},
		{"", http.MethodGet, "navigate", false, false},
	} {
		if got := reauthOnFailure(tc.problem, tc.method, tc.mode, tc.recent); got != tc.want {
			t.Errorf("reauthOnFailure(%q, %s, %q, recent=%v) = %v, want %v", tc.problem, tc.method, tc.mode, tc.recent, got, tc.want)
		}
	}
}

func TestSignInURLStaysLocal(t *testing.T) {
	for target, want := range map[string]string{
		"/quark8s/settings?tab=ssh": "/oauth2/start?rd=%2Fquark8s%2Fsettings%3Ftab%3Dssh",
		"/":                         "/oauth2/start?rd=%2F",
		"//evil.example/x":          "/oauth2/start?rd=%2F",
	} {
		r := httptest.NewRequest(http.MethodGet, "http://gw"+target, nil)
		if target == "//evil.example/x" {
			r.URL.Path, r.URL.Host = "//evil.example/x", ""
		}
		if got := signInURL(r); got != want {
			t.Errorf("signInURL(%q) = %q, want %q", target, got, want)
		}
	}
}

// Enforce mode end to end: an expired token on a page load goes to sign in once (cookie set, then the 401 page);
// an expired token on fetch gets 401; the reauth cookie never reaches the workspace.
func TestGatewayReauthOnExpiredToken(t *testing.T) {
	now := time.Now()
	s := newTestSigner(t)
	expired := "Bearer " + s.sign(t, claims(now.Add(-2*time.Hour), nil))
	serve := func(mode string, cookie bool) *httptest.ResponseRecorder {
		g := newGateway("X-Forwarded-Email", newMemRegistry(map[string]string{"jane@example.org": "jane"}), &fakeProv{}, 8080, nil)
		g.idToken = s.check(true, 0, now)
		r := httptest.NewRequest(http.MethodGet, "/quark8s/settings", nil)
		r.Header.Set("X-Forwarded-Email", "jane@example.org")
		r.Header.Set("Authorization", expired)
		r.Header.Set("Sec-Fetch-Mode", mode)
		if cookie {
			r.AddCookie(&http.Cookie{Name: reauthCookie, Value: "1"})
		}
		w := httptest.NewRecorder()
		g.ServeHTTP(w, r)
		return w
	}
	w := serve("navigate", false)
	if w.Code != http.StatusFound || w.Header().Get("Location") != "/oauth2/start?rd=%2Fquark8s%2Fsettings" {
		t.Fatalf("navigate: %d %q, want 302 to sign in", w.Code, w.Header().Get("Location"))
	}
	if c := w.Result().Cookies(); len(c) != 1 || c[0].Name != reauthCookie || !c[0].HttpOnly || !c[0].Secure {
		t.Errorf("navigate: want the HttpOnly, Secure reauth cookie, got %v", c)
	}
	if w := serve("navigate", true); w.Code != http.StatusUnauthorized || !strings.Contains(w.Body.String(), "/oauth2/start") {
		t.Errorf("navigate after a recent sign-in: %d, want the 401 page with a sign-in link", w.Code)
	}
	if w := serve("cors", false); w.Code != http.StatusUnauthorized {
		t.Errorf("fetch: %d, want 401", w.Code)
	}
	h := http.Header{"Cookie": {reauthCookie + "=1; quark=keep"}}
	stripForwarded(h)
	if got := h.Get("Cookie"); got != "quark=keep" {
		t.Errorf("stripForwarded left %q, want only Quark's cookie", got)
	}
}
