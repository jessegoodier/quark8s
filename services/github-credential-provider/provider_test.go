package main

import (
	"bytes"
	"context"
	"crypto/aes"
	"crypto/cipher"
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/aws/aws-sdk-go-v2/service/dynamodb"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb/types"
	"github.com/aws/aws-sdk-go-v2/service/kms"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"github-credential-provider/credprovider"
)

func TestUserFromActorSPIFFEID(t *testing.T) {
	for id, want := range map[string]string{
		"spiffe://substrate-actor.local/actor/u-jesse/workspace": "jesse",
		"spiffe://substrate-actor.local/actor/u-a-b/x":           "a-b",
	} {
		if got, err := userFromActorSPIFFEID(id); err != nil || got != want {
			t.Errorf("%s: got %q, %v; want %q", id, got, err, want)
		}
	}
	for _, id := range []string{
		"", "spiffe://cluster.local/ns/u-jesse/sa/workspace", // pod identity, not an actor
		"spiffe://substrate-actor.local/actor/team-a/workspace", // not a user atespace
		"spiffe://substrate-actor.local/actor/u-/workspace",
		"spiffe://substrate-actor.local/worker-for-actor/u-jesse/workspace",
		"spiffe://substrate-actor.local/actor/u-jesse/workspace/extra",
		"spiffe://substrate-actor.local/actor/u-Jesse/workspace",
		"https://substrate-actor.local/actor/u-jesse/workspace",
	} {
		if got, err := userFromActorSPIFFEID(id); err == nil {
			t.Errorf("%q: accepted as user %q", id, got)
		}
	}
}

type fakeTokens map[string]string

func (f fakeTokens) Access(_ context.Context, user string) (string, error) {
	if user == "broken" {
		return "", errors.New("dynamodb down")
	}
	if tok, ok := f[user]; ok {
		return tok, nil
	}
	return "", errNotConnected
}

// fakeKeys holds API keys by "<attr>#<user>".
type fakeKeys map[string]string

func (f fakeKeys) APIKey(_ context.Context, user string, kind apiKeyKind) (string, error) {
	if k, ok := f[kind.attr+"#"+user]; ok {
		return k, nil
	}
	return "", errNoAPIKey
}

func TestFetchSecret(t *testing.T) {
	s := &server{tokens: fakeTokens{"jesse": "ghu_jesse", "other": "ghu_other"}, keys: fakeKeys{
		"bob#jesse": "bob_jesse", "kiro#jesse": "ksk_jesse", "kiro#other": "ksk_other",
		"anthropic#jesse": "ant_jesse", "openai#jesse": "oai_jesse",
	}}
	fetch := func(actor, uri string) (string, codes.Code) {
		r, err := s.FetchSecret(context.Background(), &credprovider.FetchSecretRequest{Uri: uri, ActorSpiffeId: actor})
		return string(r.GetOpaqueBytes()), status.Code(err)
	}
	jesse := "spiffe://substrate-actor.local/actor/u-jesse/workspace"
	if got, c := fetch(jesse, uriAPI); c != codes.OK || got != "ghu_jesse" {
		t.Errorf("api: %q %v", got, c)
	}
	got, c := fetch(jesse, uriGitBasic)
	dec, _ := base64.StdEncoding.DecodeString(got)
	if c != codes.OK || string(dec) != "x-access-token:ghu_jesse" {
		t.Errorf("git-basic: %q %v", dec, c)
	}
	if got, c := fetch(jesse, uriBob); c != codes.OK || got != "bob_jesse" {
		t.Errorf("bob: %q %v", got, c)
	}
	if got, c := fetch(jesse, uriKiro); c != codes.OK || got != "ksk_jesse" {
		t.Errorf("kiro: %q %v", got, c)
	}
	if got, c := fetch(jesse, uriAnthropic); c != codes.OK || got != "ant_jesse" {
		t.Errorf("anthropic: %q %v", got, c)
	}
	if got, c := fetch(jesse, uriOpenAI); c != codes.OK || got != "oai_jesse" {
		t.Errorf("openai: %q %v", got, c)
	}
	cases := []struct {
		actor, uri string
		want       codes.Code
	}{
		{"spiffe://substrate-actor.local/actor/u-other/workspace", uriBob, codes.NotFound},
		{"spiffe://substrate-actor.local/actor/team-x/workspace", uriBob, codes.PermissionDenied},
		{"spiffe://substrate-actor.local/actor/u-nobody/workspace", uriKiro, codes.NotFound},
		{"spiffe://substrate-actor.local/actor/team-x/workspace", uriKiro, codes.PermissionDenied},
		{"spiffe://substrate-actor.local/actor/u-nobody/workspace", uriAnthropic, codes.NotFound},
		{"spiffe://substrate-actor.local/actor/team-x/workspace", uriAnthropic, codes.PermissionDenied},
		{"spiffe://substrate-actor.local/actor/u-nobody/workspace", uriOpenAI, codes.NotFound},
		{"spiffe://substrate-actor.local/actor/team-x/workspace", uriOpenAI, codes.PermissionDenied},
		{jesse, "ate-secret://" + providerName + "/kiro/other", codes.NotFound},
		{"spiffe://cluster.local/ns/agent-system/sa/workspace-gateway", uriAPI, codes.PermissionDenied},
		{"spiffe://substrate-actor.local/actor/team-x/workspace", uriAPI, codes.PermissionDenied},
		{"spiffe://substrate-actor.local/actor/u-nobody/workspace", uriAPI, codes.NotFound},
		{jesse, "ate-secret://" + providerName + "/user/other/api", codes.NotFound},
		{jesse, "ate-secret://k8s.io/default/ns/s/k", codes.NotFound},
		{"spiffe://substrate-actor.local/actor/u-broken/workspace", uriAPI, codes.Unavailable},
	}
	for _, tc := range cases {
		if got, c := fetch(tc.actor, tc.uri); c != tc.want || got != "" {
			t.Errorf("%s %s: %q %v, want %v", tc.actor, tc.uri, got, c, tc.want)
		}
	}
}

// fakeKMS is AES-GCM with the encryption context as additional data, like KMS's binding.
type fakeKMS struct{ aead cipher.AEAD }

func newFakeKMS() *fakeKMS {
	k := make([]byte, 32)
	_, _ = rand.Read(k)
	b, _ := aes.NewCipher(k)
	a, _ := cipher.NewGCM(b)
	return &fakeKMS{a}
}

func aad(c map[string]string) []byte {
	keys := make([]string, 0, len(c))
	for k := range c {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	b, _ := json.Marshal(keys)
	for _, k := range keys {
		b = append(b, c[k]...)
	}
	return b
}

func (f *fakeKMS) Encrypt(_ context.Context, in *kms.EncryptInput, _ ...func(*kms.Options)) (*kms.EncryptOutput, error) {
	n := make([]byte, f.aead.NonceSize())
	_, _ = rand.Read(n)
	return &kms.EncryptOutput{CiphertextBlob: f.aead.Seal(n, n, in.Plaintext, aad(in.EncryptionContext))}, nil
}

func (f *fakeKMS) Decrypt(_ context.Context, in *kms.DecryptInput, _ ...func(*kms.Options)) (*kms.DecryptOutput, error) {
	ns := f.aead.NonceSize()
	pt, err := f.aead.Open(nil, in.CiphertextBlob[:ns], in.CiphertextBlob[ns:], aad(in.EncryptionContext))
	if err != nil {
		return nil, errors.New("InvalidCiphertextException")
	}
	return &kms.DecryptOutput{Plaintext: pt}, nil
}

func TestSealRoundTrip(t *testing.T) {
	s := &sealer{kms: newFakeKMS(), keyID: "k"}
	ctx := context.Background()
	ct, err := s.seal(ctx, "jesse", "ghu_a", "ghr_b")
	if err != nil {
		t.Fatal(err)
	}
	if p, err := s.open(ctx, "jesse", ct); err != nil || p.Access != "ghu_a" || p.Refresh != "ghr_b" {
		t.Fatalf("open: %+v %v", p, err)
	}
	if _, err := s.open(ctx, "mallory", ct); err == nil {
		t.Fatal("ciphertext of jesse opened as mallory")
	}
	if bytes.Contains(ct, []byte("ghu_a")) {
		t.Fatal("plaintext token in ciphertext")
	}
}

func TestParseTokenResponse(t *testing.T) {
	p, err := parseTokenResponse([]byte(`{"access_token":"ghu_x","expires_in":28800,"refresh_token":"ghr_y","refresh_token_expires_in":15897600,"token_type":"bearer","scope":""}`))
	if err != nil || p.Access != "ghu_x" || p.Refresh != "ghr_y" || p.AccessExpiresIn != 8*time.Hour {
		t.Fatalf("%+v %v", p, err)
	}
	if _, err := parseTokenResponse([]byte(`{"error":"bad_refresh_token","error_description":"x"}`)); !errors.Is(err, errBadRefresh) {
		t.Fatalf("bad_refresh_token: %v", err)
	}
	if _, err := parseTokenResponse([]byte(`{"access_token":"gho_x","token_type":"bearer"}`)); err == nil {
		t.Fatal("non-expiring token accepted")
	}
}

// memStore implements the store's conditional semantics (DynamoDB condition expressions) in memory.
type memStore struct {
	mu   sync.Mutex
	recs map[string]record
}

func (m *memStore) Get(_ context.Context, user string) (*record, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	r, ok := m.recs[user]
	if !ok {
		return nil, nil
	}
	return &r, nil
}

func (m *memStore) Lease(_ context.Context, user string, v int64, until, now time.Time) (bool, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	r := m.recs[user]
	if r.Version != v || !r.LeaseUntil.Before(now) {
		return false, nil
	}
	r.LeaseUntil = until
	m.recs[user] = r
	return true, nil
}

func (m *memStore) SaveRefreshed(_ context.Context, user string, v int64, nr record) (bool, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.recs[user].Version != v {
		return false, nil
	}
	nr.Version = v + 1
	m.recs[user] = nr
	return true, nil
}

func (m *memStore) MarkReauth(_ context.Context, user string, v int64) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	r := m.recs[user]
	if r.Version == v {
		r.Reauth, r.LeaseUntil = true, time.Time{}
		m.recs[user] = r
	}
	return nil
}

// fakeGitHub enforces single-use refresh tokens: reusing one fails, like GitHub's bad_refresh_token.
type fakeGitHub struct {
	mu    sync.Mutex
	valid map[string]bool
	calls atomic.Int32
	n     int
}

func (g *fakeGitHub) Refresh(_ context.Context, rt string) (tokenPair, error) {
	g.calls.Add(1)
	time.Sleep(50 * time.Millisecond) // widen the race window
	g.mu.Lock()
	defer g.mu.Unlock()
	if !g.valid[rt] {
		return tokenPair{}, errBadRefresh
	}
	delete(g.valid, rt)
	g.n++
	nr := fmt.Sprintf("ghr_%d", g.n)
	g.valid[nr] = true
	return tokenPair{Access: fmt.Sprintf("ghu_%d", g.n), Refresh: nr, AccessExpiresIn: 8 * time.Hour, RefreshExpires: 180 * 24 * time.Hour}, nil
}

func TestRefreshRotationConcurrent(t *testing.T) {
	now := time.Now()
	st := &memStore{recs: map[string]record{"jesse": {Version: 1, Access: "ghu_old", Refresh: "ghr_0",
		AccessExp: now.Add(-time.Minute), RefreshExp: now.Add(time.Hour)}}}
	gh := &fakeGitHub{valid: map[string]bool{"ghr_0": true}}
	replicas := []*tokens{newTokens(st, gh, "a"), newTokens(st, gh, "b")} // two pods sharing the table
	for _, r := range replicas {
		r.pollEvery = 5 * time.Millisecond
	}
	var wg sync.WaitGroup
	got := make([]string, 40)
	errs := make([]error, 40)
	for i := range got {
		wg.Add(1)
		go func() {
			defer wg.Done()
			ctx, cancel := context.WithTimeout(context.Background(), 4*time.Second) // atenet-egress injectionTimeout
			defer cancel()
			got[i], errs[i] = replicas[i%2].Access(ctx, "jesse")
		}()
	}
	wg.Wait()
	for i := range got {
		if errs[i] != nil || got[i] != "ghu_1" {
			t.Fatalf("caller %d: %q %v", i, got[i], errs[i])
		}
	}
	if c := gh.calls.Load(); c != 1 {
		t.Fatalf("github refresh called %d times, want 1", c)
	}
	r, _ := st.Get(context.Background(), "jesse")
	if r.Refresh != "ghr_1" || r.Version != 2 || !gh.valid[r.Refresh] {
		t.Fatalf("stored %+v; the persisted refresh token must be the live one", r)
	}
}

func TestRefreshEarlyDoesNotBlock(t *testing.T) {
	now := time.Now()
	st := &memStore{recs: map[string]record{"jesse": {Version: 1, Access: "ghu_old", Refresh: "ghr_0",
		AccessExp: now.Add(10 * time.Minute), RefreshExp: now.Add(time.Hour)}}}
	gh := &fakeGitHub{valid: map[string]bool{"ghr_0": true}}
	tk := newTokens(st, gh, "a")
	if tok, err := tk.Access(context.Background(), "jesse"); err != nil || tok != "ghu_old" {
		t.Fatalf("%q %v", tok, err) // still valid: served at once, refresh runs behind
	}
	tk.Wait()
	if tok, _ := tk.Access(context.Background(), "jesse"); tok != "ghu_1" {
		t.Fatalf("after background refresh: %q", tok)
	}
}

func TestRefreshRejectedNeedsReauth(t *testing.T) {
	now := time.Now()
	st := &memStore{recs: map[string]record{"jesse": {Version: 1, Access: "ghu_old", Refresh: "ghr_revoked",
		AccessExp: now.Add(-time.Minute), RefreshExp: now.Add(time.Hour)}}}
	tk := newTokens(st, &fakeGitHub{valid: map[string]bool{}}, "a")
	if _, err := tk.Access(context.Background(), "jesse"); !errors.Is(err, errReauth) {
		t.Fatalf("got %v, want errReauth", err)
	}
	if _, err := tk.Access(context.Background(), "nobody"); !errors.Is(err, errNotConnected) {
		t.Fatalf("got %v, want errNotConnected", err)
	}
}

// A user who reconnects while a refresh is in flight keeps the new authorization; the refresh result is dropped.
func TestReconnectWinsOverRefresh(t *testing.T) {
	st := &memStore{recs: map[string]record{"jesse": {Version: 1, Refresh: "ghr_0"}}}
	if ok, _ := st.Lease(context.Background(), "jesse", 1, time.Now().Add(time.Minute), time.Now()); !ok {
		t.Fatal("lease")
	}
	st.recs["jesse"] = record{Version: 2, Access: "ghu_new_connect"} // workspace-gateway callback
	if ok, _ := st.SaveRefreshed(context.Background(), "jesse", 1, record{Access: "ghu_refreshed"}); ok {
		t.Fatal("stale refresh overwrote a newer connect")
	}
}

func TestAPIKeyStore(t *testing.T) {
	k := newFakeKMS()
	ctx := context.Background()
	enc := func(purpose, user, plain string) []byte {
		out, _ := k.Encrypt(ctx, &kms.EncryptInput{Plaintext: []byte(plain),
			EncryptionContext: map[string]string{"purpose": purpose, "user": user}})
		return out.CiphertextBlob
	}
	b := func(v []byte) types.AttributeValue { return &types.AttributeValueMemberB{Value: v} }
	ddb := &itemDDB{items: map[string]map[string]types.AttributeValue{
		"USER#jesse": {
			"bob_ct":        b(enc("bob-api-key", "jesse", "bob_secret")),
			"kiro_ct":       b(enc("kiro-api-key", "jesse", "ksk_secret")),
			"openrouter_ct": b(enc("openrouter-api-key", "jesse", "or_secret")),
			"anthropic_ct":  b(enc("anthropic-api-key", "jesse", "ant_secret")),
			"openai_ct":     b(enc("openai-api-key", "jesse", "oai_secret")),
		},
		"USER#mallory": {
			"bob_ct":        b(enc("bob-api-key", "jesse", "bob_secret")), // copied blob
			"kiro_ct":       b(enc("kiro-api-key", "jesse", "ksk_secret")),
			"openrouter_ct": b(enc("openrouter-api-key", "jesse", "or_secret")),
			"anthropic_ct":  b(enc("anthropic-api-key", "jesse", "ant_secret")),
			"openai_ct":     b(enc("openai-api-key", "jesse", "oai_secret")),
		},
		"USER#gh": {
			"bob_ct":        b(enc(tokenPurpose, "gh", "x")),
			"kiro_ct":       b(enc(tokenPurpose, "gh", "x")),
			"openrouter_ct": b(enc(tokenPurpose, "gh", "x")),
			"anthropic_ct":  b(enc(tokenPurpose, "gh", "x")),
			"openai_ct":     b(enc(tokenPurpose, "gh", "x")),
		}, // wrong purpose
		"USER#swap": {
			"kiro_ct":       b(enc("bob-api-key", "swap", "bob_secret")),
			"openrouter_ct": b(enc("kiro-api-key", "swap", "ksk_secret")),
			"anthropic_ct":  b(enc("openai-api-key", "swap", "oai_secret")),
			"openai_ct":     b(enc("anthropic-api-key", "swap", "ant_secret")),
		}, // swapped purposes
		"USER#onlyb": {"bob_ct": b(enc("bob-api-key", "onlyb", "bob_secret"))},
		"USER#none":  {},
	}}
	st := &awsStore{ddb: ddb, table: "users", seal: &sealer{kms: k, keyID: "k"}, plain: map[string]cachedPair{}, keys: map[string]cachedPair{}}
	for _, kind := range []apiKeyKind{bobAPIKey, kiroAPIKey, openrouterAPIKey, anthropicAPIKey, openaiAPIKey} {
		want := map[apiKeyKind]string{
			bobAPIKey: "bob_secret", kiroAPIKey: "ksk_secret", openrouterAPIKey: "or_secret",
			anthropicAPIKey: "ant_secret", openaiAPIKey: "oai_secret",
		}[kind]
		for range 2 { // the second read comes from the cache
			if got, err := st.APIKey(ctx, "jesse", kind); err != nil || got != want {
				t.Fatalf("jesse %s: %q %v", kind.attr, got, err)
			}
		}
		if _, err := st.APIKey(ctx, "none", kind); !errors.Is(err, errNoAPIKey) {
			t.Fatalf("none %s: %v", kind.attr, err)
		}
		for _, u := range []string{"mallory", "gh"} {
			if got, err := st.APIKey(ctx, u, kind); err == nil {
				t.Errorf("%s %s: decrypted %q", u, kind.attr, got)
			}
		}
	}
	if got, err := st.APIKey(ctx, "swap", kiroAPIKey); err == nil {
		t.Errorf("Bob key served as Kiro's: %q", got)
	}
	if got, err := st.APIKey(ctx, "swap", openrouterAPIKey); err == nil {
		t.Errorf("Kiro key served as OpenRouter's: %q", got)
	}
	if got, err := st.APIKey(ctx, "swap", anthropicAPIKey); err == nil {
		t.Errorf("OpenAI key served as Anthropic's: %q", got)
	}
	if got, err := st.APIKey(ctx, "swap", openaiAPIKey); err == nil {
		t.Errorf("Anthropic key served as OpenAI's: %q", got)
	}
	if _, err := st.APIKey(ctx, "onlyb", kiroAPIKey); !errors.Is(err, errNoAPIKey) {
		t.Errorf("Bob key only: %v", err)
	}
	if _, err := st.APIKey(ctx, "onlyb", openrouterAPIKey); !errors.Is(err, errNoAPIKey) {
		t.Errorf("Bob key only (openrouter): %v", err)
	}
	if _, err := st.APIKey(ctx, "onlyb", anthropicAPIKey); !errors.Is(err, errNoAPIKey) {
		t.Errorf("Bob key only (anthropic): %v", err)
	}
	if _, err := st.APIKey(ctx, "onlyb", openaiAPIKey); !errors.Is(err, errNoAPIKey) {
		t.Errorf("Bob key only (openai): %v", err)
	}
}

// itemDDB serves GetItem from a map (by pk); nothing else.
type itemDDB struct {
	ddbAPI
	items map[string]map[string]types.AttributeValue
}

func (d *itemDDB) GetItem(_ context.Context, in *dynamodb.GetItemInput, _ ...func(*dynamodb.Options)) (*dynamodb.GetItemOutput, error) {
	pk := in.Key["pk"].(*types.AttributeValueMemberS).Value
	return &dynamodb.GetItemOutput{Item: d.items[pk]}, nil
}

func TestDynamicAppSecretAndStore(t *testing.T) {
	ctx := context.Background()
	k := newFakeKMS()
	dir := t.TempDir()

	ddb := &itemDDB{items: map[string]map[string]types.AttributeValue{}}
	st := &awsStore{ddb: ddb, table: "users", seal: &sealer{kms: k, keyID: "k"}, plain: map[string]cachedPair{}, keys: map[string]cachedPair{}}
	now := time.Unix(1700000000, 0)
	src := newDynamicAppSecret(st, dir)
	src.now = func() time.Time { return now }

	// Unconfigured: neither DDB nor secret dir exists -> clean error, no panic.
	if _, err := src.Current(ctx); err == nil {
		t.Fatal("expected error when unconfigured")
	}

	// GitOps split: client-secret in Secret dir, client-id via env var.
	src.envCID = "cid-env"
	if err := os.WriteFile(filepath.Join(dir, "client-secret"), []byte("sec-dir\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	now = now.Add(appSecretCacheTTL + time.Second)
	got, err := src.Current(ctx)
	if err != nil || got.ClientID != "cid-env" || got.ClientSecret != "sec-dir" {
		t.Fatalf("env+secret fallback: got (%+v, %v)", got, err)
	}

	// Secret dir client-id overrides env var when present.
	if err := os.WriteFile(filepath.Join(dir, "client-id"), []byte("cid-file\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "client-secret"), []byte("sec-file\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	got, err = src.Current(ctx)
	if err != nil || got.ClientID != "cid-file" || got.ClientSecret != "sec-file" {
		t.Fatalf("dir fallback: got (%+v, %v)", got, err)
	}

	// META#github-app takes precedence over secret file and caches decryption by ciphertext.
	enc, err := k.Encrypt(ctx, &kms.EncryptInput{
		KeyId:             new(string),
		Plaintext:         []byte("sec-admin"),
		EncryptionContext: map[string]string{"purpose": appConfigPurpose},
	})
	if err != nil {
		t.Fatal(err)
	}
	ddb.items[appConfigPK] = map[string]types.AttributeValue{
		"client_id":        &types.AttributeValueMemberS{Value: "cid-admin"},
		"client_secret_ct": &types.AttributeValueMemberB{Value: enc.CiphertextBlob},
	}
	now = now.Add(appSecretCacheTTL + time.Second)
	got, err = src.Current(ctx)
	if err != nil || got.ClientID != "cid-admin" || got.ClientSecret != "sec-admin" {
		t.Fatalf("ddb override: got (%+v, %v)", got, err)
	}
}
