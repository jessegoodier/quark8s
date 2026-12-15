package main

// Admin dashboard under /quark8s/admin: workspaces, GitHub links, Bedrock spend and the request log, read straight
// from the finops tables (finops.tf). Without Bedrock (no LEDGER_TABLE/REALTIME_TABLE) it shows everything but spend. GET /quark8s/admin is the page, GET /quark8s/admin/stats.json the same data as
// JSON. The old /admin paths redirect here (gateway.go).
// Only admins (ADMIN_GROUPS, persona.go) may open it.
// The users-table projection never includes github_ct, bob_ct, kiro_ct, openrouter_ct, anthropic_ct or openai_ct (the encrypted tokens and API keys).

import (
	"context"
	"encoding/json"
	"fmt"
	"html/template"
	"log/slog"
	"net/http"
	"os"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	ateapi "go.ate.dev/substrate/api/ateapi/v1"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb/types"
)

const (
	adminCacheTTL = 30 * time.Second // per replica; bounds the Scan/Query load when the page is left open
	adminDays     = 7
	adminEvents   = 50
	maxPages      = 20 // per Scan/Query; at 1 MB a page this is far more than the cluster holds
)

var startedAt = time.Now()

type adminDDB interface {
	Scan(context.Context, *dynamodb.ScanInput, ...func(*dynamodb.Options)) (*dynamodb.ScanOutput, error)
	Query(context.Context, *dynamodb.QueryInput, ...func(*dynamodb.Options)) (*dynamodb.QueryOutput, error)
	BatchGetItem(context.Context, *dynamodb.BatchGetItemInput, ...func(*dynamodb.Options)) (*dynamodb.BatchGetItemOutput, error)
}

type adminSource struct {
	ddb                           adminDDB
	users, reqs, ledger, realtime string
	cap                           int                                                    // WORKSPACE_CAP
	defaultLimit                  float64                                                // bedrock-finops-proxy's DEFAULT_DAILY_LIMIT_USD
	templateDir                   string                                                 // template-<persona>.yaml, for the current template of each persona
	actor                         func(context.Context, actorRef) (*ateapi.Actor, error) // nil: no live actor columns
	now                           func() time.Time
	mu                            sync.Mutex // held while collecting, so concurrent viewers share one read
	cached                        *adminStats
}

type adminStats struct {
	Generated     time.Time
	Replica       string
	Started       time.Time
	Cap, Claimed  int
	GitHubEnabled bool
	Bedrock       bool           // bedrock-finops-proxy's tables are set (LEDGER_TABLE, REALTIME_TABLE); false: no spend
	Status        map[string]int // ws_status -> count
	GitHubLinked  int
	ActiveNow     int // workspaces with a Bedrock request in flight
	SpendToday    float64
	Spend7d       float64
	Requests7d    int
	Errors7d      int // ledger rows with status >= 400
	Tokens7d      tokenCounts
	Days          []daySpend
	Models        []modelSpend
	Users         []adminUser
	Visitors      []adminUser  // SSO visitors without a workspace (SEEN#<email>): Email, Groups, GroupsSeen, SSOSeen
	Extras        []adminExtra // admins' extra workspaces (WS#<id>#<name>, extra.go), not deleted ones; by owner, name
	Events        []adminEvent
	SSHGroupsOff  map[string]bool // groups whose SSH is off (ssh_policy.go)
	Problems      []string        // sources that could not be read; the rest of the page still renders
}

type tokenCounts struct{ Input, Output, CacheRead, CacheWrite int64 }

type daySpend struct {
	Day      string
	USD      float64
	Requests int
	Pct      int // bar height against the busiest day
}

type modelSpend struct {
	Model    string
	USD      float64
	Requests int
	Tokens   tokenCounts
}

type adminUser struct {
	User, Email, Ref, Status, Detail string
	Updated                          time.Time
	GitName                          string
	GitHubLogin, GitHubStatus        string
	GitHubRefreshExp                 time.Time
	LimitUSD, TodayUSD, WeekUSD      float64
	Requests7d                       int
	InFlight                         int64
	LastActive                       time.Time
	Persona                          string   // the live template's persona; the stored one until the actor is read
	Groups                           []string // SSO groups when last seen (registry.go SetGroups); nil: not seen yet
	GroupsSeen                       time.Time
	Extras                           []string // names of the user's extra workspaces
	TeamGroups                       []string // the Groups that PERSONA_GROUPS maps to a persona
	GroupPersona                     string   // what those groups give a new workspace now ("" when Groups is nil)
	Template, State, Pod, Node       string   // the live actor (ate-api)
	CurrentTemplate, CurrentImage    string   // what template-<Persona>.yaml pins now; Template != CurrentTemplate: migrate
	SSOSeen                          time.Time
	SSHAccess                        string // ssh_policy.go: sshUserOn, sshUserOff, "" follows the groups
	atespace, actor                  string
}

// adminExtra is one extra workspace. Its spend is its owner's (one quota per user), so it has no spend columns.
type adminExtra struct {
	User, Email, Name, Persona, Status, Detail string
	Updated                                    time.Time
}

type adminEvent struct {
	Time                                      time.Time
	User, Email, Action, Result, Detail, Node string
}

// proj builds a ProjectionExpression with every name aliased (action, status and others are reserved words).
func proj(attrs ...string) (*string, map[string]string) {
	names := map[string]string{}
	parts := make([]string, len(attrs))
	for i, a := range attrs {
		k := "#p" + strconv.Itoa(i)
		names[k], parts[i] = a, k
	}
	return aws.String(strings.Join(parts, ", ")), names
}

func numF(item map[string]types.AttributeValue, k string) float64 {
	v, _ := item[k].(*types.AttributeValueMemberN)
	if v == nil {
		return 0
	}
	f, _ := strconv.ParseFloat(v.Value, 64)
	return f
}

func unix(item map[string]types.AttributeValue, k string) time.Time {
	if v := num(item, k); v > 0 {
		return time.Unix(v, 0)
	}
	return time.Time{}
}

// stats returns the cached snapshot, or collects a new one.
func (a *adminSource) stats(ctx context.Context, g *gateway) *adminStats {
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.cached != nil && a.now().Sub(a.cached.Generated) < adminCacheTTL {
		return a.cached
	}
	ctx, cancel := context.WithTimeout(ctx, 15*time.Second)
	defer cancel()
	st := a.collect(ctx)
	st.Replica, _ = os.Hostname()
	st.Started, st.GitHubEnabled = startedAt, g.github.configured(ctx)
	for i := range st.Users {
		if u := &st.Users[i]; u.Groups != nil {
			list := strings.Join(u.Groups, ",")
			u.TeamGroups, u.GroupPersona = g.teams.teamGroups(list), g.teams.pick([]string{list}, g.personas.def)
		}
	}
	if len(st.Problems) == 0 { // a partial read is shown once, not cached
		a.cached = st
	}
	return st
}

// forget drops the cached snapshot, after an admin changed something in it (this replica's; others age out).
func (a *adminSource) forget() {
	a.mu.Lock()
	defer a.mu.Unlock()
	a.cached = nil
}

func (a *adminSource) collect(ctx context.Context) *adminStats {
	now := a.now().UTC()
	st := &adminStats{Generated: a.now(), Cap: a.cap, Status: map[string]int{}, Bedrock: a.ledger != "" && a.realtime != ""}
	problem := func(src string, err error) {
		slog.Error("admin", "source", src, "err", err)
		st.Problems = append(st.Problems, src+": "+err.Error())
	}
	if err := a.readUsers(ctx, st); err != nil {
		problem("users", err)
		return st
	}
	today := now.Format("2006-01-02")
	from := time.Date(now.Year(), now.Month(), now.Day(), 0, 0, 0, 0, time.UTC).AddDate(0, 0, 1-adminDays)
	for i := range adminDays {
		st.Days = append(st.Days, daySpend{Day: from.AddDate(0, 0, i).Format("2006-01-02")})
	}

	var wg sync.WaitGroup
	var mu sync.Mutex // guards st.Problems from the goroutines
	errs := map[string]error{}
	run := func(src string, f func() error) {
		wg.Add(1)
		go func() {
			defer wg.Done()
			if err := f(); err != nil {
				mu.Lock()
				errs[src] = err
				mu.Unlock()
			}
		}()
	}
	// The readers share st.Users: each writes only its own fields and reads only User/atespace/actor, set above.
	var led ledgerAgg
	if st.Bedrock {
		run("realtime", func() error { return a.readRealtime(ctx, st.Users, today) })
		run("ledger", func() error { return a.readLedger(ctx, st.Users, from, &led) })
	}
	var events []adminEvent
	run("requests", func() (err error) { events, err = a.readEvents(ctx, st.Users); return })
	if a.actor != nil {
		run("actors", func() error { return a.readActors(ctx, st.Users) })
	}
	wg.Wait()
	for _, src := range []string{"realtime", "ledger", "requests", "actors"} {
		if errs[src] != nil {
			problem(src, errs[src])
		}
	}

	st.Events = events
	st.Requests7d, st.Errors7d, st.Tokens7d = led.requests, led.errors, led.tokens
	for i := range st.Days {
		if d := led.days[st.Days[i].Day]; d != nil {
			st.Days[i].USD, st.Days[i].Requests = d.USD, d.Requests
		}
	}
	for _, m := range led.models {
		st.Models = append(st.Models, *m)
	}
	sort.Slice(st.Models, func(i, j int) bool { return st.Models[i].USD > st.Models[j].USD })
	peak := 0.0
	for _, d := range st.Days {
		peak = max(peak, d.USD)
	}
	for i := range st.Days {
		if peak > 0 {
			st.Days[i].Pct = int(st.Days[i].USD / peak * 100)
		}
	}
	for _, u := range st.Users {
		st.SpendToday += u.TodayUSD
		st.Spend7d += u.WeekUSD
		if u.InFlight > 0 {
			st.ActiveNow++
		}
	}
	sort.Slice(st.Users, func(i, j int) bool {
		if st.Users[i].WeekUSD != st.Users[j].WeekUSD {
			return st.Users[i].WeekUSD > st.Users[j].WeekUSD
		}
		return st.Users[i].User < st.Users[j].User
	})
	sort.Slice(st.Extras, func(i, j int) bool {
		if st.Extras[i].User != st.Extras[j].User {
			return st.Extras[i].User < st.Extras[j].User
		}
		return st.Extras[i].Name < st.Extras[j].Name
	})
	for i := range st.Users {
		for _, x := range st.Extras {
			if x.User == st.Users[i].User {
				st.Users[i].Extras = append(st.Users[i].Extras, x.Name)
			}
		}
	}
	return st
}

func (a *adminSource) readUsers(ctx context.Context, st *adminStats) error {
	pe, names := proj("pk", "email", "n", "ws_atespace", "ws_actor", "ws_status", "ws_updated", "ws_detail", "git_name",
		"github_login", "github_status", "github_refresh_exp", "daily_limit_usd", "persona", "sso_groups", "sso_groups_seen",
		"sso_seen", "user", "name", "ssh_access", "groups_off")
	in := &dynamodb.ScanInput{TableName: &a.users, ProjectionExpression: pe, ExpressionAttributeNames: names}
	for range maxPages {
		out, err := a.ddb.Scan(ctx, in)
		if err != nil {
			return err
		}
		for _, it := range out.Items {
			pk := str(it, "pk")
			switch {
			case pk == "META#workspaces":
				st.Claimed = int(num(it, "n"))
			case pk == sshPolicyKey:
				st.SSHGroupsOff = stringSet(it, "groups_off")
			case strings.HasPrefix(pk, "WS#") && str(it, "ws_status") != statusDeleted: // registry.go ClaimExtra
				st.Extras = append(st.Extras, adminExtra{User: str(it, "user"), Email: str(it, "email"), Name: str(it, "name"),
					Persona: str(it, "persona"), Status: str(it, "ws_status"), Detail: str(it, "ws_detail"),
					Updated: unix(it, "ws_updated")})
			case strings.HasPrefix(pk, "SEEN#"): // registry.go SetVisitorSeen
				v := adminUser{Email: str(it, "email"), SSOSeen: unix(it, "sso_seen")}
				if gs := str(it, "sso_groups"); gs != "" {
					v.Groups, v.GroupsSeen = strings.Split(gs, ","), unix(it, "sso_groups_seen")
				}
				st.Visitors = append(st.Visitors, v)
			case strings.HasPrefix(pk, "USER#") && str(it, "email") != "": // no email: GitHub attributes only
				u := adminUser{User: strings.TrimPrefix(pk, "USER#"), Email: str(it, "email"),
					atespace: str(it, "ws_atespace"), actor: str(it, "ws_actor"),
					Status: str(it, "ws_status"), Detail: str(it, "ws_detail"), Updated: unix(it, "ws_updated"),
					GitName: str(it, "git_name"), GitHubLogin: str(it, "github_login"),
					GitHubStatus: str(it, "github_status"), GitHubRefreshExp: unix(it, "github_refresh_exp"),
					LimitUSD: numF(it, "daily_limit_usd"), Persona: str(it, "persona"),
					SSOSeen: unix(it, "sso_seen"), SSHAccess: str(it, "ssh_access")}
				if gs := str(it, "sso_groups"); gs != "" {
					u.Groups, u.GroupsSeen = strings.Split(gs, ","), unix(it, "sso_groups_seen")
				}
				if u.Persona == "" { // created before personas existed (registry.go)
					u.Persona = defaultPersona
				}
				u.Ref = u.atespace + "/" + u.actor
				if u.LimitUSD == 0 {
					u.LimitUSD = a.defaultLimit
				}
				st.Status[u.Status]++
				if u.GitHubStatus == "ok" {
					st.GitHubLinked++
				}
				st.Users = append(st.Users, u)
			}
		}
		if len(out.LastEvaluatedKey) == 0 {
			return nil
		}
		in.ExclusiveStartKey = out.LastEvaluatedKey
	}
	return fmt.Errorf("more than %d pages", maxPages)
}

// readRealtime reads today's spend counter and the Bedrock activity counter of every user (bedrock-finops-proxy store.go).
func (a *adminSource) readRealtime(ctx context.Context, users []adminUser, day string) error {
	type ref struct {
		i     int
		quota bool
	}
	keys := map[string]ref{}
	for i := range users { // index, never copy: the ledger goroutine writes other fields of the same elements
		keys["quota:daily:"+users[i].User+":"+day] = ref{i, true}
		keys["actor:activity:"+users[i].atespace+"/"+users[i].actor] = ref{i, false}
	}
	var pending []map[string]types.AttributeValue
	for k := range keys {
		pending = append(pending, key(k))
	}
	pe, names := proj("pk", "spend_usd", "in_flight", "last_ts")
	for tries := 0; len(pending) > 0; tries++ {
		if tries == 5 {
			return fmt.Errorf("%d keys still unprocessed", len(pending))
		}
		batch := pending[:min(len(pending), 100)]
		out, err := a.ddb.BatchGetItem(ctx, &dynamodb.BatchGetItemInput{RequestItems: map[string]types.KeysAndAttributes{
			a.realtime: {Keys: batch, ProjectionExpression: pe, ExpressionAttributeNames: names}}})
		if err != nil {
			return err
		}
		pending = append(pending[len(batch):], out.UnprocessedKeys[a.realtime].Keys...)
		for _, it := range out.Responses[a.realtime] {
			r, ok := keys[str(it, "pk")]
			if !ok {
				continue
			}
			if r.quota {
				users[r.i].TodayUSD = numF(it, "spend_usd")
				continue
			}
			users[r.i].LastActive = unix(it, "last_ts")
			// A crashed proxy pod leaks +1 (store.go); an hour without a start or end means nothing is running.
			if a.now().Sub(users[r.i].LastActive) < time.Hour {
				users[r.i].InFlight = num(it, "in_flight")
			}
		}
	}
	return nil
}

var personaOf = regexp.MustCompile(`^workspace-([a-z0-9-]+)-v\d+$`) // template metadata.name, as scripts/workspace.py

// readActors reads each workspace actor from ate-api (template, state, worker) and the template its persona pins now.
func (a *adminSource) readActors(ctx context.Context, users []adminUser) error {
	current := map[string]*ateapi.ActorTemplate{}
	var firstErr error
	for i := range users { // index, never copy (see readRealtime)
		u := &users[i]
		if u.actor == "" {
			continue
		}
		act, err := a.actor(ctx, actorRef{u.atespace, u.actor})
		if err != nil {
			if firstErr == nil {
				firstErr = fmt.Errorf("%s: %w", u.Ref, err)
			}
			continue
		}
		u.Template = act.GetActorTemplate().GetName()
		u.State = strings.ToLower(strings.TrimPrefix(act.GetStatus().GetState().String(), "ACTOR_STATE_"))
		if w := act.GetStatus().GetWorkerAssignment(); w != nil {
			u.Pod, u.Node = w.GetWorkerNamespace()+"/"+w.GetWorkerPod(), w.GetNodeName()
		}
		if m := personaOf.FindStringSubmatch(sourceTemplate(u.Template)); m != nil {
			u.Persona = m[1]
		}
		t, seen := current[u.Persona]
		if !seen && personaName.MatchString(u.Persona) { // it becomes a file name
			t, _ = loadProto[ateapi.ActorTemplate](templatePath(a.templateDir, u.Persona)) // missing: nothing to compare
			current[u.Persona] = t
		}
		if t != nil {
			u.CurrentTemplate = strings.TrimSuffix(u.Template, sourceTemplate(u.Template)) + t.GetMetadata().GetName()
			if cs := t.GetContainers(); len(cs) > 0 {
				u.CurrentImage = cs[0].GetImage()
			}
		}
	}
	return firstErr
}

type ledgerAgg struct {
	requests, errors int
	tokens           tokenCounts
	days             map[string]*daySpend
	models           map[string]*modelSpend
}

func (t *tokenCounts) add(it map[string]types.AttributeValue) {
	t.Input += num(it, "input_tokens")
	t.Output += num(it, "output_tokens")
	t.CacheRead += num(it, "cache_read_tokens")
	t.CacheWrite += num(it, "cache_write_tokens")
}

// readLedger sums each user's ledger rows since from (one row per Bedrock call, pk USER#<id>, sk TS#<rfc3339>#<req>).
func (a *adminSource) readLedger(ctx context.Context, users []adminUser, from time.Time, agg *ledgerAgg) error {
	agg.days, agg.models = map[string]*daySpend{}, map[string]*modelSpend{}
	pe, names := proj("sk", "model_id", "cost_usd", "status", "input_tokens", "output_tokens", "cache_read_tokens",
		"cache_write_tokens")
	names["#pk"], names["#sk"] = "pk", "sk"
	for i := range users {
		in := &dynamodb.QueryInput{TableName: &a.ledger, ProjectionExpression: pe, ExpressionAttributeNames: names,
			KeyConditionExpression: aws.String("#pk = :p AND #sk >= :from"),
			ExpressionAttributeValues: map[string]types.AttributeValue{
				":p": s("USER#" + users[i].User), ":from": s("TS#" + from.Format(time.RFC3339))}}
		for page := 0; ; page++ {
			if page == maxPages {
				return fmt.Errorf("USER#%s: more than %d pages", users[i].User, maxPages)
			}
			out, err := a.ddb.Query(ctx, in)
			if err != nil {
				return err
			}
			for _, it := range out.Items {
				cost := numF(it, "cost_usd")
				users[i].WeekUSD += cost
				users[i].Requests7d++
				agg.requests++
				if num(it, "status") >= 400 {
					agg.errors++
				}
				agg.tokens.add(it)
				if sk := str(it, "sk"); len(sk) >= 13 {
					d := agg.days[sk[3:13]]
					if d == nil {
						d = &daySpend{}
						agg.days[sk[3:13]] = d
					}
					d.USD += cost
					d.Requests++
				}
				m := agg.models[str(it, "model_id")]
				if m == nil {
					m = &modelSpend{Model: str(it, "model_id")}
					agg.models[m.Model] = m
				}
				m.USD += cost
				m.Requests++
				m.Tokens.add(it)
			}
			if len(out.LastEvaluatedKey) == 0 {
				break
			}
			in.ExclusiveStartKey = out.LastEvaluatedKey
		}
	}
	return nil
}

// readEvents returns the newest request-log rows (registry.go Log) across all users, "-" (cap reached) included.
func (a *adminSource) readEvents(ctx context.Context, users []adminUser) ([]adminEvent, error) {
	pe, names := proj("sk", "email", "action", "result", "detail", "node")
	names["#pk"] = "pk"
	ids := []string{"-"}
	for i := range users { // index, never copy (see readRealtime)
		ids = append(ids, users[i].User)
	}
	var events []adminEvent
	for _, id := range ids {
		out, err := a.ddb.Query(ctx, &dynamodb.QueryInput{TableName: &a.reqs, ProjectionExpression: pe,
			ExpressionAttributeNames: names, KeyConditionExpression: aws.String("#pk = :p"),
			ExpressionAttributeValues: map[string]types.AttributeValue{":p": s("USER#" + id)},
			ScanIndexForward:          aws.Bool(false), Limit: aws.Int32(adminEvents)})
		if err != nil {
			return nil, err
		}
		for _, it := range out.Items {
			ts, _, _ := strings.Cut(str(it, "sk"), "#")
			t, _ := time.Parse(time.RFC3339Nano, ts)
			events = append(events, adminEvent{Time: t, User: id, Email: str(it, "email"), Action: str(it, "action"),
				Result: str(it, "result"), Detail: str(it, "detail"), Node: str(it, "node")})
		}
	}
	sort.Slice(events, func(i, j int) bool { return events[i].Time.After(events[j].Time) })
	return events[:min(len(events), adminEvents)], nil
}

func (g *gateway) serveAdmin(w http.ResponseWriter, r *http.Request, email string) {
	if !g.isAdmin(r) {
		page(w, http.StatusForbidden, "Admins only.")
		return
	}
	if r.URL.Path == sshAccessPath && g.sshPolicy != nil {
		g.saveSSHAccess(w, r, email) // ssh_policy.go
		return
	}
	if r.URL.Path == githubAdminPath || strings.HasPrefix(r.URL.Path, githubAdminPath+"/") {
		g.serveGitHubAdmin(w, r, email) // github_app.go
		return
	}
	if r.Method != http.MethodGet {
		page(w, http.StatusMethodNotAllowed, "GET only.")
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("X-Frame-Options", "DENY")
	if path := r.URL.Path; path == resourcesPath || strings.HasPrefix(path, resourcesPath+"/") || path == resourcesPath+".js" {
		g.serveResources(w, r) // resources.go
		return
	}
	switch r.URL.Path {
	case adminPath, adminPath + "/":
		st := g.admin.stats(r.Context(), g)
		w.Header().Set("Content-Type", "text/html; charset=utf-8")
		w.Header().Set("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'")
		if err := adminPage.Execute(w, adminView{adminStats: st, Email: email}); err != nil {
			slog.Error("admin page", "err", err)
		}
	case groupsPath:
		st := g.admin.stats(r.Context(), g)
		people, groups := groupsOf(st)
		w.Header().Set("Content-Type", "text/html; charset=utf-8")
		w.Header().Set("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; script-src 'self'; form-action 'self'")
		v := groupsView{Generated: st.Generated, Problems: st.Problems, People: people, Groups: groups,
			SSHMode: g.sshMode, SSHAdmins: g.admins, SSHGroupsOff: st.SSHGroupsOff}
		if err := groupsPage.Execute(w, v); err != nil {
			slog.Error("groups page", "err", err)
		}
	case groupsPath + ".js":
		w.Header().Set("Content-Type", "text/javascript; charset=utf-8")
		w.Header().Set("X-Content-Type-Options", "nosniff")
		_, _ = w.Write([]byte(groupsJS))
	case adminPath + "/stats.json":
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(g.admin.stats(r.Context(), g))
	default:
		page(w, http.StatusNotFound, "Not found.")
	}
}

type adminView struct {
	*adminStats
	Email string
}

var adminFuncs = template.FuncMap{
	"usd": func(v float64) string { return fmt.Sprintf("$%.2f", v) },
	"count": func(v any) string {
		s := fmt.Sprint(v)
		for i := len(s) - 3; i > 0 && s[i-1] != '-'; i -= 3 {
			s = s[:i] + "," + s[i:]
		}
		return s
	},
	"ago": func(t time.Time) string {
		if t.IsZero() {
			return "never"
		}
		d := time.Since(t)
		switch {
		case d < 0:
			return "in " + (-d).Round(time.Minute).String()
		case d < time.Minute:
			return "just now"
		case d < time.Hour:
			return fmt.Sprintf("%dm ago", int(d.Minutes()))
		case d < 48*time.Hour:
			return fmt.Sprintf("%dh ago", int(d.Hours()))
		}
		return fmt.Sprintf("%dd ago", int(d.Hours()/24))
	},
	"stamp": func(t time.Time) string {
		if t.IsZero() {
			return "-"
		}
		return t.UTC().Format("2006-01-02 15:04 UTC")
	},
	"pct": func(a, b float64) int {
		if b <= 0 {
			return 0
		}
		return min(int(a/b*100), 100)
	},
	"ipct":   func(a, b int) int { return min(a*100/max(b, 1), 100) },
	"float":  func(v int64) float64 { return float64(v) },
	"inputs": func(t tokenCounts) int64 { return t.Input + t.CacheRead + t.CacheWrite },
	"short":  func(s string) string { return s[min(len(s), 5):] }, // "2026-11-18" -> "11-18"
}

// adminTableCSS is the cards and tables of the admin pages.
const adminTableCSS = `.card{background:var(--bg-subtle);border:1px solid var(--border);border-radius:6px;padding:16px}
.card h2{font-size:14px;font-weight:600;margin:0 0 12px}
table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:8px;border-bottom:1px solid var(--border-muted);vertical-align:top}
th{color:var(--fg-muted);font-weight:600;font-size:12px}td.n,th.n{text-align:right;font-variant-numeric:tabular-nums}
.scroll{overflow-x:auto}`

var adminPage = template.Must(template.New("admin").Funcs(adminFuncs).Parse(pageHead + `<title>Workspaces · quark8s admin</title>
<meta http-equiv="refresh" content="60">
<style>
.admin{display:grid;gap:24px}.admin section{margin:0}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(11rem,1fr));gap:12px}
.kpi .label{color:var(--fg-muted);font-size:12px;font-weight:600}
.kpi .value{font-size:24px;font-weight:600;margin-top:4px}.kpi .sub{color:var(--fg-muted);font-size:12px}
.meter{height:6px;background:var(--border-muted);border-radius:3px;margin-top:8px;overflow:hidden}.meter>span{display:block;height:100%;background:var(--accent)}
.cols{display:grid;grid-template-columns:2fr 1fr;gap:24px}@media (max-width:960px){.cols{grid-template-columns:1fr}}
.chart{display:flex;align-items:flex-end;gap:8px;height:10rem;border-bottom:1px solid var(--border)}
.bar{flex:1;display:flex;flex-direction:column;justify-content:flex-end;height:100%;text-align:center}
.bar span{display:block;background:var(--accent);border-radius:4px 4px 0 0;min-height:2px}
.bar small{color:var(--fg-muted);font-size:11px}.days{display:flex;gap:8px}.days div{flex:1;text-align:center;color:var(--fg-muted);font-size:12px;padding-top:4px}
` + adminTableCSS + `.detail{max-width:28rem;overflow-wrap:anywhere;color:var(--fg-muted);font-size:12px}
.pill.ok{color:var(--success)}.pill.reauth_required{color:var(--attention)}.pill.full{color:var(--danger)}
.live{display:inline-block;width:8px;height:8px;border-radius:50%;background:var(--success);margin-right:6px}
.problems{border-color:rgba(248,81,73,.4);color:#ffdcd7}
tr.main td{border-bottom:0}tr.drawer td{padding-top:0}
details.drawer>summary{cursor:pointer;color:var(--fg-muted);font-size:12px;width:max-content}
details.drawer[open]>summary{margin-bottom:8px}details.drawer dl{background:var(--bg);border:1px solid var(--border-muted);border-radius:6px;padding:12px;grid-template-columns:auto 1fr auto 1fr}
.pill.running{color:var(--success)}.pill.stale{color:var(--attention)}
dl{display:grid;grid-template-columns:auto 1fr;gap:4px 16px;margin:0}dt{color:var(--fg-muted)}dd{margin:0;overflow-wrap:anywhere}
</style>` + adminBar(adminPath) + `
<h1>Workspaces</h1>
<p class="desc">Updated {{stamp .Generated}} · refreshes every minute · signed in as {{.Email}} · <a href="` + adminPath + `/stats.json">JSON</a></p>
<div class="admin">
{{if .Problems}}<div class="card problems" role="alert"><b>Some data could not be read:</b>
<ul>{{range .Problems}}<li>{{.}}</li>{{end}}</ul></div>{{end}}


<section class="kpis">
<div class="card kpi"><div class="label">Workspaces</div><div class="value">{{.Claimed}} / {{.Cap}}</div>
<div class="sub">{{index .Status "ready"}} ready · {{index .Status "creating"}} creating · {{index .Status "failed"}} failed</div>
<div class="meter"><span style="width:{{ipct .Claimed .Cap}}%"></span></div></div>
{{if .Bedrock}}<div class="card kpi"><div class="label">Active now</div><div class="value">{{.ActiveNow}}</div>
<div class="sub">Bedrock request in flight</div></div>
{{end}}<div class="card kpi"><div class="label">GitHub linked</div><div class="value">{{.GitHubLinked}} / {{len .Users}}</div>
<div class="sub">{{if .GitHubEnabled}}app connected{{else}}GitHub onboarding off{{end}}</div></div>
{{if .Bedrock}}<div class="card kpi"><div class="label">Spend today (UTC)</div><div class="value">{{usd .SpendToday}}</div>
<div class="sub">{{usd .Spend7d}} over {{len .Days}} days</div></div>
<div class="card kpi"><div class="label">Bedrock calls, {{len .Days}}d</div><div class="value">{{count .Requests7d}}</div>
<div class="sub">{{.Errors7d}} errors · {{count .Tokens7d.Output}} output tokens</div></div>
<div class="card kpi"><div class="label">Cache read share</div><div class="value">{{pct (float .Tokens7d.CacheRead) (float (inputs .Tokens7d))}}%</div>
<div class="sub">of {{count (inputs .Tokens7d)}} input tokens</div></div>{{end}}
</section>

{{if .Bedrock}}<section class="cols">
<div class="card"><h2>Daily spend (UTC)</h2>
<div class="chart">{{range .Days}}<div class="bar" title="{{.Day}}: {{usd .USD}}, {{.Requests}} calls"><small>{{usd .USD}}</small><span style="height:{{.Pct}}%"></span></div>{{end}}</div>
<div class="days">{{range .Days}}<div>{{short .Day}}</div>{{end}}</div></div>
<div class="card"><h2>By model, {{len .Days}}d</h2>
{{if .Models}}<table><tr><th>Model</th><th class="n">Calls</th><th class="n">Spend</th></tr>
{{range .Models}}<tr><td>{{.Model}}</td><td class="n">{{count .Requests}}</td><td class="n">{{usd .USD}}</td></tr>{{end}}</table>
{{else}}<p class="muted">No Bedrock calls yet.</p>{{end}}</div>
</section>{{else}}<div class="card"><h2>Bedrock</h2><p class="muted">Bedrock is off on this cluster (no LEDGER_TABLE and
REALTIME_TABLE), so there is no spend to show. CPU and memory are on <a href="` + resourcesPath + `">Resources</a>.</p></div>{{end}}

<section class="card"><h2>Workspaces</h2><div class="scroll">
<table><tr><th>User</th><th>Groups → persona</th><th>Workstation</th><th>Status</th><th>GitHub</th>{{if .Bedrock}}<th class="n">Today / limit</th><th class="n">{{len .Days}}d spend</th>
<th class="n">Calls</th><th>Last Bedrock call</th>{{end}}<th>Updated</th></tr>
{{range .Users}}<tr class="main">
<td><b>{{.User}}</b><div class="muted">{{.Email}}</div></td>
<td>{{if not .Groups}}<span class="muted">groups not seen yet</span>{{else if .TeamGroups}}{{range $i, $g := .TeamGroups}}{{if $i}}, {{end}}{{$g}}{{end}}{{else}}<span class="muted">no persona group</span>{{end}}
<div class="muted">→ {{.Persona}}</div>{{if and .GroupPersona (ne .GroupPersona .Persona)}}<span class="pill stale" title="a new workspace for these groups gets {{.GroupPersona}}">groups give {{.GroupPersona}}</span>{{end}}</td>
<td>{{.Ref}}{{if .Template}}<div class="muted">{{.Template}}</div>{{end}}
{{if .State}}<span class="pill {{.State}}">{{.State}}</span>{{end}}{{if and .Template .CurrentTemplate (ne .Template .CurrentTemplate)}} <span class="pill stale" title="current: {{.CurrentTemplate}}">migrate pending</span>{{end}}</td>
<td><span class="pill {{.Status}}">{{.Status}}</span>{{if .Detail}}<div class="detail">{{.Detail}}</div>{{end}}</td>
<td>{{if .GitHubLogin}}{{.GitHubLogin}} <span class="pill {{.GitHubStatus}}">{{.GitHubStatus}}</span>
{{if not .GitHubRefreshExp.IsZero}}<div class="muted">refresh expires {{ago .GitHubRefreshExp}}</div>{{end}}{{else}}<span class="muted">not linked</span>{{end}}</td>
{{if $.Bedrock}}<td class="n">{{usd .TodayUSD}} / {{usd .LimitUSD}}<div class="meter"><span style="width:{{pct .TodayUSD .LimitUSD}}%"></span></div></td>
<td class="n">{{usd .WeekUSD}}</td><td class="n">{{count .Requests7d}}</td>
<td>{{if gt .InFlight 0}}<span class="live"></span>{{.InFlight}} running{{else}}{{ago .LastActive}}{{end}}</td>{{end}}
<td title="{{stamp .Updated}}">{{ago .Updated}}</td></tr>
<tr class="drawer"><td colspan="{{if $.Bedrock}}10{{else}}6{{end}}"><details class="drawer"><summary>Details</summary><dl>
<dt>Email</dt><dd>{{.Email}}</dd><dt>User id</dt><dd>{{.User}}</dd>
<dt>Assigned persona</dt><dd>{{.Persona}}</dd><dt>Groups give</dt><dd>{{or .GroupPersona "-"}}</dd>
<dt>SSO groups</dt><dd class="groups">{{if .Groups}}{{range $i, $g := .Groups}}{{if $i}}, {{end}}{{$g}}{{end}}<div class="muted">seen {{ago .GroupsSeen}}</div>{{else}}not seen yet{{end}}</dd><dt>Persona groups</dt><dd>{{if .TeamGroups}}{{range $i, $g := .TeamGroups}}{{if $i}}, {{end}}{{$g}}{{end}}{{else}}-{{end}}</dd>
<dt>SSO seen</dt><dd>{{if not .SSOSeen.IsZero}}{{stamp .SSOSeen}} ({{ago .SSOSeen}}){{else}}-{{end}}</dd>
<dt>Actor</dt><dd>{{.Ref}}</dd><dt>Actor state</dt><dd>{{or .State "-"}}</dd>
<dt>Template</dt><dd>{{or .Template "-"}}</dd><dt>Current template</dt><dd>{{or .CurrentTemplate "-"}}</dd>
<dt>Image (current)</dt><dd>{{or .CurrentImage "-"}}</dd><dt>Worker</dt><dd>{{or .Pod "-"}}{{if .Node}} on {{.Node}}{{end}}</dd>
<dt>Status</dt><dd>{{.Status}}{{if .Detail}}: {{.Detail}}{{end}}</dd><dt>Updated</dt><dd>{{stamp .Updated}}</dd>
<dt>Git name</dt><dd>{{or .GitName "-"}}</dd><dt>GitHub</dt><dd>{{or .GitHubLogin "not linked"}}{{if .GitHubStatus}} ({{.GitHubStatus}}){{end}}{{if not .GitHubRefreshExp.IsZero}}, refresh expires {{stamp .GitHubRefreshExp}}{{end}}</dd>
{{if $.Bedrock}}<dt>Spend</dt><dd>{{usd .TodayUSD}} today of {{usd .LimitUSD}} · {{usd .WeekUSD}} over {{len $.Days}} days</dd><dt>Bedrock</dt><dd>{{count .Requests7d}} calls · last {{stamp .LastActive}}{{if gt .InFlight 0}} · {{.InFlight}} running{{end}}</dd>{{end}}
</dl></details></td></tr>
{{else}}<tr><td colspan="{{if $.Bedrock}}10{{else}}6{{end}}" class="muted">No workspaces yet.</td></tr>{{end}}
</table></div></section>

{{if .Extras}}<section class="card"><h2>Extra workspaces</h2><div class="scroll">
<table><tr><th>Owner</th><th>Name</th><th>Persona</th><th>Status</th><th>Updated</th></tr>
{{range .Extras}}<tr><td><b>{{.User}}</b><div class="muted">{{.Email}}</div></td><td class="mono">{{.Name}}</td><td>{{.Persona}}</td>
<td><span class="pill {{.Status}}">{{.Status}}</span>{{if .Detail}}<div class="detail">{{.Detail}}</div>{{end}}</td>
<td title="{{stamp .Updated}}">{{ago .Updated}}</td></tr>
{{end}}</table></div></section>{{end}}

<section class="cols">
<div class="card"><h2>Recent activity</h2><div class="scroll">
<table><tr><th>When</th><th>User</th><th>Action</th><th>Result</th><th>Node</th></tr>
{{range .Events}}<tr><td title="{{stamp .Time}}">{{ago .Time}}</td><td>{{.User}}<div class="muted">{{.Email}}</div></td>
<td>{{.Action}}</td><td><span class="pill {{.Result}}">{{.Result}}</span>{{if .Detail}}<div class="detail">{{.Detail}}</div>{{end}}</td>
<td class="muted">{{.Node}}</td></tr>
{{else}}<tr><td colspan="5" class="muted">Nothing logged in the last 90 days.</td></tr>{{end}}
</table></div></div>
<div class="card"><h2>Gateway</h2><dl>
<dt>Replica</dt><dd>{{.Replica}}</dd>
<dt>Up since</dt><dd>{{stamp .Started}} ({{ago .Started}})</dd>
<dt>Workspace cap</dt><dd>{{.Cap}}</dd>
<dt>GitHub onboarding</dt><dd>{{if .GitHubEnabled}}on{{else}}off{{end}}</dd>
{{if .Bedrock}}<dt>Tokens, {{len .Days}}d</dt><dd>{{count .Tokens7d.Input}} in · {{count .Tokens7d.Output}} out<br>
{{count .Tokens7d.CacheRead}} cache read · {{count .Tokens7d.CacheWrite}} cache write</dd>{{end}}
</dl><p class="muted">Data is cached for 30 s per replica.</p></div>
</section>
</div>` + pageEnd))
