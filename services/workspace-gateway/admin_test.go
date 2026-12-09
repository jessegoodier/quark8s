package main

import (
	"context"
	"encoding/json"
	"net/http"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	ateapi "go.ate.dev/substrate/api/ateapi/v1"

	"github.com/aws/aws-sdk-go-v2/service/dynamodb"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb/types"
)

type fakeAdminDDB struct {
	users    []map[string]types.AttributeValue
	realtime map[string]map[string]types.AttributeValue
	ledger   map[string][]map[string]types.AttributeValue // pk -> rows
	reqs     map[string][]map[string]types.AttributeValue
	scanned  []*dynamodb.ScanInput
	queries  atomic.Int32
}

func (f *fakeAdminDDB) Scan(_ context.Context, in *dynamodb.ScanInput, _ ...func(*dynamodb.Options)) (*dynamodb.ScanOutput, error) {
	f.scanned = append(f.scanned, in)
	return &dynamodb.ScanOutput{Items: f.users}, nil
}

func (f *fakeAdminDDB) Query(_ context.Context, in *dynamodb.QueryInput, _ ...func(*dynamodb.Options)) (*dynamodb.QueryOutput, error) {
	f.queries.Add(1)
	pk := in.ExpressionAttributeValues[":p"].(*types.AttributeValueMemberS).Value
	if *in.TableName == "ledger" {
		from := in.ExpressionAttributeValues[":from"].(*types.AttributeValueMemberS).Value
		var out []map[string]types.AttributeValue
		for _, it := range f.ledger[pk] {
			if str(it, "sk") >= from {
				out = append(out, it)
			}
		}
		return &dynamodb.QueryOutput{Items: out}, nil
	}
	return &dynamodb.QueryOutput{Items: f.reqs[pk]}, nil
}

func (f *fakeAdminDDB) BatchGetItem(_ context.Context, in *dynamodb.BatchGetItemInput, _ ...func(*dynamodb.Options)) (*dynamodb.BatchGetItemOutput, error) {
	var items []map[string]types.AttributeValue
	for _, k := range in.RequestItems["realtime"].Keys {
		if it, ok := f.realtime[str(k, "pk")]; ok {
			items = append(items, it)
		}
	}
	return &dynamodb.BatchGetItemOutput{Responses: map[string][]map[string]types.AttributeValue{"realtime": items}}, nil
}

func nf(v string) types.AttributeValue { return &types.AttributeValueMemberN{Value: v} }

func TestAdminDashboard(t *testing.T) {
	now := time.Date(2026, 11, 18, 15, 0, 0, 0, time.UTC)
	f := &fakeAdminDDB{
		users: []map[string]types.AttributeValue{
			{"pk": s("META#workspaces"), "n": nf("2")},
			{"pk": s("EMAIL#admin@example.com")},
			{"pk": s("USER#jesse"), "email": s("admin@example.com"), "ws_atespace": s("u-jesse"), "ws_actor": s("workspace"),
				"ws_status": s("ready"), "github_login": s("octocat"), "github_status": s("ok"), "daily_limit_usd": nf("25"),
				"persona":    s("base"), // stale: the live template says claude
				"sso_groups": s("aaa_everyone,quark8s_admins"), "sso_groups_seen": nf(strconv.FormatInt(now.Unix()-120, 10))},
			{"pk": s("USER#jane"), "email": s("jane@example.org"), "ws_atespace": s("u-jane"), "ws_actor": s("workspace"),
				"ws_status": s("failed"), "ws_detail": s("<script>boom</script>"), "sso_groups": s("quark8s_admins")},
			{"pk": s("USER#nogroups"), "email": s("ng@example.org"), "ws_atespace": s("u-nogroups"), "ws_actor": s("workspace"),
				"ws_status": s("ready")},
			{"pk": s("USER#ghost"), "github_login": s("ghost")}, // GitHub attributes only, never claimed
			{"pk": s("SEEN#new@example.org"), "email": s("new@example.org"), "sso_groups": s("quark8s_users"),
				"sso_seen": nf(strconv.FormatInt(now.Unix()-30, 10)), "sso_groups_seen": nf(strconv.FormatInt(now.Unix()-30, 10))},
			{"pk": s("SEEN#jane@example.org"), "email": s("jane@example.org"), "sso_groups": s("stale_group")}, // before her workspace
			{"pk": s("WS#jane#kc-eng"), "email": s("jane@example.org"), "user": s("jane"), "name": s("kc-eng"),
				"persona": s("engineering"), "ws_status": s("ready")},
			{"pk": s("WS#jane#old-one"), "email": s("jane@example.org"), "user": s("jane"), "name": s("old-one"), "ws_status": s("deleted")},
		},
		realtime: map[string]map[string]types.AttributeValue{
			"quota:daily:jesse:2026-11-18":     {"pk": s("quota:daily:jesse:2026-11-18"), "spend_usd": nf("1.5")},
			"actor:activity:u-jesse/workspace": {"pk": s("actor:activity:u-jesse/workspace"), "in_flight": nf("1"), "last_ts": nf(strconv.FormatInt(now.Unix()-60, 10))},
			"actor:activity:u-jane/workspace":  {"pk": s("actor:activity:u-jane/workspace"), "in_flight": nf("3"), "last_ts": nf("1700000000")},
		},
		ledger: map[string][]map[string]types.AttributeValue{"USER#jesse": {
			{"sk": s("TS#2026-11-01T10:00:00Z#old"), "cost_usd": nf("100"), "model_id": s("claude-opus-5-5")}, // before the window
			{"sk": s("TS#2026-11-17T10:00:00Z#a"), "cost_usd": nf("2"), "model_id": s("claude-sonnet-5-5"), "status": nf("200"),
				"input_tokens": nf("10"), "cache_read_tokens": nf("90"), "output_tokens": nf("1234")},
			{"sk": s("TS#2026-11-18T10:00:00Z#b"), "cost_usd": nf("1.5"), "model_id": s("claude-opus-5-5"), "status": nf("500")},
		}},
		reqs: map[string][]map[string]types.AttributeValue{
			"USER#jane": {{"sk": s("2026-11-18T09:00:00Z#create"), "action": s("create"), "result": s("failed"), "detail": s("x")}},
			"USER#-":    {{"sk": s("2026-11-18T11:00:00Z#create"), "action": s("create"), "result": s("full")}},
		},
	}
	reg := newMemRegistry(nil)
	g := newGateway("X-Forwarded-Email", reg, &fakeProv{}, 8080, nil)
	g.personas = &personaSet{names: []string{"base", "bedrock-users"}, def: "base"}
	g.teams = teams{{"quark8s_admins", "bedrock-users"}}
	g.admin = &adminSource{ddb: f, users: "users", reqs: "requests", ledger: "ledger", realtime: "realtime", cap: 2,
		defaultLimit: 10, now: func() time.Time { return now }, templateDir: "../../k8s/workspaces",
		actor: func(_ context.Context, ref actorRef) (*ateapi.Actor, error) {
			if ref.atespace == "u-jane" {
				return &ateapi.Actor{ActorTemplate: &ateapi.ObjectRef{Name: "workspace-base-v1"},
					Status: &ateapi.ActorStatus{State: ateapi.ActorState_ACTOR_STATE_SUSPENDED}}, nil
			}
			return &ateapi.Actor{ActorTemplate: &ateapi.ObjectRef{Name: "workspace-bedrock-users-v1"},
				Status: &ateapi.ActorStatus{State: ateapi.ActorState_ACTOR_STATE_RUNNING,
					WorkerAssignment: &ateapi.WorkerAssignment{WorkerNamespace: "ate-workspaces", WorkerPod: "w-1", NodeName: "ip-10-0-0-1"}}}, nil
		}}

	// Logged in without a workspace still reaches the page; no identity does not.
	if rec := onboardReq(g, http.MethodGet, "/quark8s/admin", "", ""); rec.Code != http.StatusUnauthorized {
		t.Fatalf("no identity: %d", rec.Code)
	}
	rec := onboardReq(g, http.MethodGet, "/quark8s/admin", "someone@example.org", "")
	if rec.Code != http.StatusOK {
		t.Fatalf("admin: %d %s", rec.Code, rec.Body)
	}
	body := rec.Body.String()
	for _, want := range []string{"2 / 2", "admin@example.com", "octocat", "$1.50 / $25.00", "$0.00 / $10.00",
		"$3.50", "claude-sonnet-5-5", "&lt;script&gt;boom", "1 running", "full", "1,234 output tokens", "90%",
		"quark8s_admins", "→ bedrock-users", "workspace-bedrock-users-v1", "running", "migrate pending",
		"ate-workspaces/w-1 on ip-10-0-0-1", "workspace/agents@sha256:", "<summary>Details</summary>",
		"→ base", "suspended", "aaa_everyone, quark8s_admins", "groups give bedrock-users", "groups not seen yet",
		"<h2>Extra workspaces</h2>", `<td class="mono">kc-eng</td>`} {
		if !strings.Contains(body, want) {
			t.Errorf("page lacks %q", want)
		}
	}
	if strings.Contains(body, "ghost") || strings.Contains(body, "<script>") || strings.Contains(body, "old-one") {
		t.Error("unclaimed user, deleted extra workspace or unescaped detail on the page")
	}
	if csp := rec.Header().Get("Content-Security-Policy"); !strings.Contains(csp, "default-src 'none'") {
		t.Errorf("csp %q", csp)
	}
	if pe := *f.scanned[0].ProjectionExpression; strings.Contains(pe, "github_ct") {
		t.Error("scan projects github_ct")
	}

	// The Groups page: visitors without a workspace too, a workspace user's record winning over her visitor record.
	rec = onboardReq(g, http.MethodGet, groupsPath, "someone@example.org", "")
	body = rec.Body.String()
	for _, want := range []string{"<h1>Groups</h1>", "new@example.org", `<span class="grp">quark8s_users</span>`,
		`<b>quark8s_users</b>`, "admin@example.com, jane@example.org", "groups not seen yet", `<span class="muted">none</span>`,
		`<th data-col="login">Last login</th>`, "<td>kc-eng</td>", `<script src="/quark8s/admin/groups.js" defer></script>`} {
		if !strings.Contains(body, want) {
			t.Errorf("groups page lacks %q", want)
		}
	}
	if strings.Contains(body, "stale_group") || strings.Contains(body, "ghost") {
		t.Error("groups page shows a superseded visitor record or an unclaimed user")
	}
	if csp := rec.Header().Get("Content-Security-Policy"); !strings.Contains(csp, "script-src 'self'") || !strings.Contains(csp, "default-src 'none'") {
		t.Errorf("groups csp %q", csp)
	}
	if rec = onboardReq(g, http.MethodGet, groupsPath+".js", "someone@example.org", ""); !strings.HasPrefix(rec.Header().Get("Content-Type"), "text/javascript") ||
		!strings.Contains(rec.Body.String(), "localStorage") {
		t.Errorf("groups.js: %q %.80s", rec.Header().Get("Content-Type"), rec.Body)
	}
	for _, v := range f.scanned[0].ExpressionAttributeNames {
		if v == "github_ct" {
			t.Error("scan projects github_ct")
		}
	}

	// Cached: a second view inside the TTL reads nothing.
	q := f.queries.Load()
	rec = onboardReq(g, http.MethodGet, "/quark8s/admin/stats.json", "someone@example.org", "")
	var st adminStats
	if err := json.Unmarshal(rec.Body.Bytes(), &st); err != nil || f.queries.Load() != q || len(f.scanned) != 1 {
		t.Fatalf("json %v, queries %d -> %d, scans %d", err, q, f.queries.Load(), len(f.scanned))
	}
	if st.Spend7d != 3.5 || st.SpendToday != 1.5 || st.Requests7d != 2 || st.Errors7d != 1 || st.ActiveNow != 1 ||
		st.GitHubLinked != 1 || st.Status["failed"] != 1 || len(st.Events) != 2 || st.Events[0].Result != "full" {
		t.Errorf("stats %+v", st)
	}
	if d := st.Days[len(st.Days)-1]; d.Day != "2026-11-18" || d.USD != 1.5 || len(st.Days) != adminDays {
		t.Errorf("days %+v", st.Days)
	}

	g.admins = parseAdminGroups("boss_group") // onboardReq sends quark8s_admins
	for _, p := range []string{"/quark8s/admin", "/quark8s/admin/stats.json", groupsPath, groupsPath + ".js"} {
		if rec := onboardReq(g, http.MethodGet, p, "someone@example.org", ""); rec.Code != http.StatusForbidden {
			t.Errorf("non-admin %s: %d", p, rec.Code)
		}
	}
	g.admins = parseAdminGroups(defaultAdminGroups)
	if rec := onboardReq(g, http.MethodGet, "/quark8s/admin", "boss@example.com", ""); rec.Code != http.StatusOK {
		t.Errorf("admin: %d", rec.Code)
	}
	if rec := onboardReq(g, http.MethodPost, "/quark8s/admin", "someone@example.org", "http://example.com"); rec.Code != http.StatusMethodNotAllowed {
		t.Errorf("post: %d", rec.Code)
	}
	if rec := onboardReq(g, http.MethodGet, "/quark8s/admin/nope", "someone@example.org", ""); rec.Code != http.StatusNotFound {
		t.Errorf("unknown: %d", rec.Code)
	}
}
