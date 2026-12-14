package main

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/aws/aws-sdk-go-v2/service/dynamodb"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb/types"
	"github.com/aws/aws-sdk-go-v2/service/kms"
)

type memAppDDB struct {
	items map[string]map[string]types.AttributeValue
}

func newMemAppDDB() *memAppDDB {
	return &memAppDDB{items: map[string]map[string]types.AttributeValue{}}
}

func (m *memAppDDB) GetItem(_ context.Context, in *dynamodb.GetItemInput, _ ...func(*dynamodb.Options)) (*dynamodb.GetItemOutput, error) {
	pk := in.Key["pk"].(*types.AttributeValueMemberS).Value
	return &dynamodb.GetItemOutput{Item: m.items[pk]}, nil
}

func (m *memAppDDB) PutItem(_ context.Context, in *dynamodb.PutItemInput, _ ...func(*dynamodb.Options)) (*dynamodb.PutItemOutput, error) {
	pk := in.Item["pk"].(*types.AttributeValueMemberS).Value
	if in.ConditionExpression != nil && strings.Contains(*in.ConditionExpression, "attribute_not_exists(pk)") {
		if _, exists := m.items[pk]; exists {
			return nil, &types.ConditionalCheckFailedException{}
		}
	}
	cp := map[string]types.AttributeValue{}
	for k, v := range in.Item {
		cp[k] = v
	}
	m.items[pk] = cp
	return &dynamodb.PutItemOutput{}, nil
}

func (m *memAppDDB) UpdateItem(_ context.Context, in *dynamodb.UpdateItemInput, _ ...func(*dynamodb.Options)) (*dynamodb.UpdateItemOutput, error) {
	pk := in.Key["pk"].(*types.AttributeValueMemberS).Value
	it := m.items[pk]
	if it == nil {
		it = map[string]types.AttributeValue{"pk": in.Key["pk"]}
		m.items[pk] = it
	}
	expr := *in.UpdateExpression
	if strings.Contains(expr, "REMOVE slug, client_id, client_secret_ct") {
		delete(it, "slug")
		delete(it, "client_id")
		delete(it, "client_secret_ct")
		it["updated"] = in.ExpressionAttributeValues[":now"]
		return &dynamodb.UpdateItemOutput{}, nil
	}
	it["slug"] = in.ExpressionAttributeValues[":slug"]
	it["client_id"] = in.ExpressionAttributeValues[":cid"]
	it["client_secret_ct"] = in.ExpressionAttributeValues[":ct"]
	it["updated"] = in.ExpressionAttributeValues[":now"]
	return &dynamodb.UpdateItemOutput{}, nil
}

type fakeAppKMS struct {
	lastEncCtx map[string]string
	lastDecCtx map[string]string
	decrypts   int
}

func (f *fakeAppKMS) Encrypt(_ context.Context, in *kms.EncryptInput, _ ...func(*kms.Options)) (*kms.EncryptOutput, error) {
	f.lastEncCtx = in.EncryptionContext
	return &kms.EncryptOutput{CiphertextBlob: append([]byte("enc:"), in.Plaintext...)}, nil
}

func (f *fakeAppKMS) Decrypt(_ context.Context, in *kms.DecryptInput, _ ...func(*kms.Options)) (*kms.DecryptOutput, error) {
	f.lastDecCtx = in.EncryptionContext
	f.decrypts++
	return &kms.DecryptOutput{Plaintext: bytes.TrimPrefix(in.CiphertextBlob, []byte("enc:"))}, nil
}

func TestAWSGitHubAppStorePriorityAndReload(t *testing.T) {
	dir := t.TempDir()
	ddb := newMemAppDDB()
	kmsFake := &fakeAppKMS{}
	now := time.Unix(1700000000, 0)

	st := newAWSGitHubAppStore(ddb, kmsFake, "users", "alias/key", dir)
	st.now = func() time.Time { return now }

	// Unconfigured: neither DDB nor secret files exist -> nil, nil.
	cfg, err := st.LoadGitHubApp(context.Background())
	if err != nil || cfg != nil {
		t.Fatalf("unconfigured: got (%+v, %v), want (nil, nil)", cfg, err)
	}

	// GitOps split: client-secret in Secret directory, client-id & slug via env vars.
	st.envCID, st.envSlug = "cid-env", "slug-env"
	if err := os.WriteFile(filepath.Join(dir, "client-secret"), []byte("sec-dir\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	now = now.Add(githubAppCacheTTL + time.Second)
	cfg, err = st.LoadGitHubApp(context.Background())
	if err != nil || cfg == nil || cfg.Source != "secret" || cfg.ClientID != "cid-env" || cfg.Slug != "slug-env" || cfg.ClientSecret != "sec-dir" {
		t.Fatalf("gitops env+secret: got (%+v, %v)", cfg, err)
	}

	// Secret directory keys override env vars when present.
	if err := os.WriteFile(filepath.Join(dir, "client-id"), []byte("cid-file\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "slug"), []byte("file-app\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "client-secret"), []byte("sec-file\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	cfg, err = st.LoadGitHubApp(context.Background())
	if err != nil || cfg == nil || cfg.Source != "secret" || cfg.ClientID != "cid-file" || cfg.Slug != "file-app" || cfg.ClientSecret != "sec-file" {
		t.Fatalf("file fallback: got (%+v, %v)", cfg, err)
	}

	// Admin saves META#github-app -> takes precedence over secret dir, KMS-sealed with purpose=github-app-config.
	if err := st.SaveGitHubApp(context.Background(), githubAppConfig{Slug: "admin-app", ClientID: "cid-admin", ClientSecret: "sec-admin"}); err != nil {
		t.Fatalf("SaveGitHubApp: %v", err)
	}
	if kmsFake.lastEncCtx["purpose"] != githubAppConfigPurpose {
		t.Fatalf("wrong KMS context: %v", kmsFake.lastEncCtx)
	}
	cfg, err = st.LoadGitHubApp(context.Background())
	if err != nil || cfg == nil || cfg.Source != "admin" || cfg.ClientID != "cid-admin" || cfg.ClientSecret != "sec-admin" {
		t.Fatalf("admin override: got (%+v, %v)", cfg, err)
	}

	// Another replica reading META#github-app decrypts once and caches by ciphertext.
	st2 := newAWSGitHubAppStore(ddb, kmsFake, "users", "alias/key", dir)
	st2.now = func() time.Time { return now }
	cfg2, err := st2.LoadGitHubApp(context.Background())
	if err != nil || cfg2 == nil || cfg2.ClientSecret != "sec-admin" || kmsFake.lastDecCtx["purpose"] != githubAppConfigPurpose {
		t.Fatalf("replica load: got (%+v, %v), ctx=%v", cfg2, err, kmsFake.lastDecCtx)
	}
	now = now.Add(githubAppCacheTTL + time.Second)
	if _, err := st2.LoadGitHubApp(context.Background()); err != nil {
		t.Fatal(err)
	}
	if kmsFake.decrypts != 1 {
		t.Fatalf("expected cached plaintext without extra KMS decrypt, got %d decrypts", kmsFake.decrypts)
	}

	// DeleteGitHubApp clears META#github-app -> falls back to mounted secret file.
	if err := st.DeleteGitHubApp(context.Background()); err != nil {
		t.Fatalf("DeleteGitHubApp: %v", err)
	}
	cfg, err = st.LoadGitHubApp(context.Background())
	if err != nil || cfg == nil || cfg.Source != "secret" || cfg.ClientID != "cid-file" {
		t.Fatalf("after delete fallback: got (%+v, %v)", cfg, err)
	}

	// ManifestStateKey is created once and shared across replicas.
	k1, err := st.ManifestStateKey(context.Background())
	if err != nil || len(k1) != 32 {
		t.Fatalf("ManifestStateKey 1: len=%d err=%v", len(k1), err)
	}
	k2, err := st2.ManifestStateKey(context.Background())
	if err != nil || !bytes.Equal(k1, k2) {
		t.Fatalf("ManifestStateKey mismatch across replicas: err=%v", err)
	}
}

func TestBuildGitHubAppManifest(t *testing.T) {
	raw, err := buildGitHubAppManifest("my-quark8s", []string{"https://t4.example.com", "http://localhost:8080"}, "localhost:8080", true)
	if err != nil {
		t.Fatalf("buildGitHubAppManifest: %v", err)
	}
	var m map[string]any
	if err := json.Unmarshal([]byte(raw), &m); err != nil {
		t.Fatal(err)
	}
	if m["redirect_url"] != "http://localhost:8080/quark8s/admin/github/callback" {
		t.Errorf("redirect_url = %v", m["redirect_url"])
	}
	if m["setup_url"] != "http://localhost:8080/quark8s/settings" {
		t.Errorf("setup_url = %v", m["setup_url"])
	}
	cbs, _ := m["callback_urls"].([]any)
	if len(cbs) != 2 || cbs[0] != "https://t4.example.com/github/callback" || cbs[1] != "http://localhost:8080/github/callback" {
		t.Errorf("callback_urls = %v", cbs)
	}
	perms, _ := m["default_permissions"].(map[string]any)
	if perms["contents"] != "write" || perms["pull_requests"] != "write" || perms["workflows"] != "write" || perms["actions"] != "read" {
		t.Errorf("unexpected permissions: %v", perms)
	}
	if _, hasAdmin := perms["administration"]; hasAdmin {
		t.Errorf("must not request administration permission")
	}
	if m["public"] != true {
		t.Errorf("public = %v, want true when requested", m["public"])
	}

	// The admin form leaves "Public app" unchecked, so the default app is private to its owner.
	raw, err = buildGitHubAppManifest("my-quark8s", []string{"https://t4.example.com"}, "t4.example.com", false)
	if err != nil {
		t.Fatalf("buildGitHubAppManifest private: %v", err)
	}
	m = nil
	if err := json.Unmarshal([]byte(raw), &m); err != nil {
		t.Fatal(err)
	}
	if m["public"] != false {
		t.Errorf("public = %v, want false", m["public"])
	}
}

func TestGitHubAdminSetupFlowAndHotReload(t *testing.T) {
	ghAPI := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost && r.URL.Path == "/app-manifests/goodcode123/conversions" {
			w.WriteHeader(http.StatusCreated)
			_, _ = w.Write([]byte(`{"id":42,"slug":"my-quark8s","client_id":"Iv23liABC","client_secret":"sec_xyz","pem":"PRIVATE-KEY-IGNORED"}`))
			return
		}
		w.WriteHeader(http.StatusNotFound)
	}))
	t.Cleanup(ghAPI.Close)

	appStore := &staticGitHubAppStore{} // starts unconfigured
	gh := newDynamicGitHubConnect(appStore, []string{"https://t4.example.com"}, &fakeStore{})
	gh.apiURL = ghAPI.URL
	gh.webURL = "https://github.com"

	reg := newMemRegistry(map[string]string{"admin@x.com": "admin", "user@x.com": "alice"})
	g := newGateway("X-Forwarded-Email", reg, &fakeProv{}, 8080, &routerDialer{})
	g.admin = &adminSource{now: time.Now}
	g.admins = parseAdminGroups("quark8s_admins")
	g.github = gh

	req := func(method, target, email, groups string, form url.Values) *httptest.ResponseRecorder {
		var body *strings.Reader
		if form != nil {
			body = strings.NewReader(form.Encode())
		} else {
			body = strings.NewReader("")
		}
		r := httptest.NewRequest(method, target, body)
		r.Host = "t4.example.com"
		r.Header.Set("X-Forwarded-Email", email)
		if groups != "" {
			r.Header.Set("X-Forwarded-Groups", groups)
		}
		if method == http.MethodPost {
			r.Header.Set("Content-Type", "application/x-www-form-urlencoded")
			r.Header.Set("Origin", "https://t4.example.com")
		}
		w := httptest.NewRecorder()
		g.ServeHTTP(w, r)
		return w
	}

	// Non-admin is refused.
	if w := req(http.MethodGet, githubAdminPath, "user@x.com", "quark8s_users", nil); w.Code != http.StatusForbidden {
		t.Fatalf("non-admin GET = %d, want 403", w.Code)
	}

	// Admin GET renders the explanatory drawer and GitHub Docs links.
	if w := req(http.MethodGet, githubAdminPath, "admin@x.com", "quark8s_admins", nil); w.Code != http.StatusOK ||
		!strings.Contains(w.Body.String(), "<summary>Why configure a GitHub App?</summary>") ||
		!strings.Contains(w.Body.String(), "https://docs.github.com/en/apps/oauth-apps/building-oauth-apps/differences-between-github-apps-and-oauth-apps") {
		t.Fatalf("admin GET missing drawer or docs link: %d %s", w.Code, w.Body.String())
	}
	// Private by default: the "Public app" checkbox starts unchecked.
	if w := req(http.MethodGet, githubAdminPath, "admin@x.com", "quark8s_admins", nil); !strings.Contains(w.Body.String(), `<input type="checkbox" name="public" value="1">`) {
		t.Fatalf("admin GET: Public app checkbox should start unchecked: %s", w.Body.String())
	}

	// Before setup, /quark8s/github/connect returns 503 cleanly.
	if w := req(http.MethodGet, githubPath, "user@x.com", "quark8s_users", nil); w.Code != http.StatusServiceUnavailable {
		t.Fatalf("unconfigured connect = %d, want 503", w.Code)
	}

	// Admin starts manifest creation for an org.
	w := req(http.MethodPost, githubAppCreatePath, "admin@x.com", "quark8s_admins", url.Values{
		"name":   {"my-quark8s"},
		"org":    {"acme-org"},
		"public": {"1"},
	})
	if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "https://github.com/organizations/acme-org/settings/apps/new?state=") {
		t.Fatalf("manifest create: %d %s", w.Code, w.Body.String())
	}

	// Extract state from the rendered form action and simulate GitHub's callback.
	key, _ := appStore.ManifestStateKey(context.Background())
	state := signManifestState(key, "admin@x.com", gh.now())
	w = req(http.MethodGet, githubAppCallbackPath+"?code=goodcode123&state="+url.QueryEscape(state), "admin@x.com", "quark8s_admins", nil)
	if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "QUARK8S_GITHUB_APP_CLIENT_SECRET=sec_xyz") {
		t.Fatalf("manifest callback: %d %s", w.Code, w.Body.String())
	}
	if appStore.cfg == nil || appStore.cfg.ClientID != "Iv23liABC" || appStore.cfg.Slug != "my-quark8s" {
		t.Fatalf("saved app = %+v", appStore.cfg)
	}

	// Hot reload: user /quark8s/github/connect immediately redirects with the new client_id.
	w = req(http.MethodGet, githubPath, "user@x.com", "quark8s_users", nil)
	if w.Code != http.StatusFound || !strings.Contains(w.Header().Get("Location"), "client_id=Iv23liABC") {
		t.Fatalf("post-setup connect: %d %s", w.Code, w.Header().Get("Location"))
	}

	// Manual update rotates the secret.
	w = req(http.MethodPost, githubAppManualPath, "admin@x.com", "quark8s_admins", url.Values{
		"slug":          {"my-quark8s"},
		"client_id":     {"Iv23liABC"},
		"client_secret": {"sec_rotated"},
	})
	if w.Code != http.StatusSeeOther || appStore.cfg.ClientSecret != "sec_rotated" {
		t.Fatalf("manual save: %d %+v", w.Code, appStore.cfg)
	}

	// Delete clears the in-app config.
	w = req(http.MethodPost, githubAppDeletePath, "admin@x.com", "quark8s_admins", url.Values{})
	if w.Code != http.StatusSeeOther || appStore.cfg != nil {
		t.Fatalf("delete: %d %+v", w.Code, appStore.cfg)
	}
}
