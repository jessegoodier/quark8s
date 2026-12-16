package main

import (
	"fmt"
	"net/http"
	"os"
	"regexp"
	"strings"
	"testing"
)

// The deployed PERSONA_GROUPS (k8s/platform/workspace-gateway/deployment.yaml) parses against the real templates, gives
// each group the persona we expect, and every group in it can sign in (oauth2-proxy's allowed_groups).
func TestDeployedPersonaGroups(t *testing.T) {
	dep, err := os.ReadFile("../../k8s/platform/workspace-gateway/deployment.yaml")
	if err != nil {
		t.Fatal(err)
	}
	m := regexp.MustCompile(`- name: PERSONA_GROUPS\s+value: (\S+)`).FindSubmatch(dep)
	if m == nil {
		t.Fatal("no PERSONA_GROUPS in deployment.yaml")
	}
	ps, err := loadPersonas("../../k8s/workspaces", defaultPersona)
	if err != nil {
		t.Fatal(err)
	}
	tm, err := parseTeams(string(m[1]), ps)
	if err != nil {
		t.Fatal(err)
	}
	for groups, want := range map[string]string{
		"quark8s_profile_bedrock_users":                             "base",
		"quark8s_profile_engineering":                               "engineering",
		"quark8s_profile_engineering,quark8s_profile_bedrock_users": "engineering", // independent of Bedrock
		"quark8s_admins":                                            "base",        // admin rights (ADMIN_GROUPS), not a persona
		"quark8s_admins,quark8s_profile_engineering":                "engineering",
		"quark8s_users":                                             "base",
		"quark8s_claude":                                            "base", // unmapped group falls back to default
	} {
		if got := tm.pick([]string{groups}, ps.def); got != want {
			t.Errorf("groups %s: persona %q, want %q", groups, got, want)
		}
	}
	values, err := os.ReadFile("../../k8s/platform/oauth2-proxy/values.yaml")
	if err != nil {
		t.Fatal(err)
	}
	allowed := regexp.MustCompile(`allowed_groups = \[([^\]]*)\]`).FindSubmatch(values)
	if allowed == nil {
		t.Fatal("no allowed_groups in oauth2-proxy values.yaml")
	}
	for _, r := range tm.rules() {
		if !strings.Contains(string(allowed[1]), `"`+r.Group+`"`) {
			t.Errorf("%s maps to %s but is not in oauth2-proxy's allowed_groups", r.Group, r.Persona)
		}
	}
}

// The advanced page lists the persona rules in PERSONA_GROUPS order, then the default.
func TestAdvancedPagePersonaRules(t *testing.T) {
	const email = "jane.doe@example.org"
	g := newGateway("X-Forwarded-Email", newMemRegistry(map[string]string{email: "jane-doe"}), &fakeProv{}, 8080, &routerDialer{})
	g.personas = &personaSet{names: []string{"base", "data", "engineering"}, def: "base"}
	var err error
	if g.teams, err = parseTeams("data_team=data,quark8s_profile_engineering=engineering", g.personas); err != nil {
		t.Fatal(err)
	}
	b := onboardReq(g, http.MethodGet, advancedPath, email, "").Body.String()
	want := []string{`id="personas"`,
		`<td>1</td><td class="mono">data_team</td><td class="nw">data</td>`,
		`<td>2</td><td class="mono">quark8s_profile_engineering</td><td class="nw">engineering</td>`,
		`<td class="muted">else</td><td class="muted">anyone else</td><td class="nw">base</td>`}
	at := 0
	for _, w := range want {
		i := strings.Index(b[at:], w)
		if i < 0 {
			t.Fatalf("advanced page lacks %q (in order) in %s", w, b)
		}
		at += i + len(w)
	}
	if s := onboardReq(g, http.MethodGet, settingsPath, email, "").Body.String(); strings.Contains(s, `id="personas"`) {
		t.Error("settings page shows the persona rules")
	}
}

func TestT3Pairing(t *testing.T) {
	ps, err := loadPersonas("../../k8s/workspaces", defaultPersona)
	if err != nil {
		t.Fatal(err)
	}
	if ps.has("t3") || ps.has("bedrock-users") {
		t.Fatal(ps.names)
	}
	const email = "jane.doe@example.org"
	reg := newMemRegistry(nil)
	ws, _, err := reg.Claim(t.Context(), email, "base", workspaceConfig{Orchestrator: "t3"})
	if err != nil {
		t.Fatal(err)
	}
	if err := reg.SetStatus(t.Context(), ws.User, statusReady, ""); err != nil {
		t.Fatal(err)
	}
	prov := &fakeProv{t3Token: "ABC123TOKEN"}
	g := newGateway("X-Forwarded-Email", reg, prov, 8080, &routerDialer{})
	g.personas = ps

	rec := onboardReq(g, http.MethodPost, "/quark8s/pair", email, "https://t4.example")
	if rec.Code != http.StatusSeeOther {
		t.Fatalf("pairBrowser status = %d, want 303", rec.Code)
	}
	if got := rec.Header().Get("Location"); got != "/pair#token=ABC123TOKEN" {
		t.Fatalf("pairBrowser Location = %q, want /pair#token=ABC123TOKEN", got)
	}
	if len(prov.t3Refs) != 1 || prov.t3Refs[0] != (actorRef{atespace: "u-jane-doe", name: actorName}) {
		t.Fatalf("T3Pair called with %v", prov.t3Refs)
	}

	prov.t3Err = fmt.Errorf("workspace endpoint /t3-pair: HTTP 404: %w", errT3PairUnsupported)
	rec = onboardReq(g, http.MethodPost, "/quark8s/pair", email, "https://t4.example")
	if rec.Code != http.StatusOK {
		t.Fatalf("pairBrowser 404 status = %d, want 200", rec.Code)
	}
	if !strings.Contains(rec.Body.String(), "does not support T3 Code pairing") {
		t.Fatalf("pairBrowser 404 body did not explain unsupported image: %s", rec.Body.String())
	}
}
