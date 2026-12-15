package main

// Workspace registry in the users table (finops.tf):
//   EMAIL#<email>   {user}                                    one claim per SSO identity
//   USER#<id>       {email, ws_atespace, ws_actor, ws_status (creating/ready/failed/updating), ws_updated, ws_detail, persona, orchestrator, bedrock, sso_groups, sso_groups_seen, git_name, git_email, bob_ct, bob_updated, kiro_ct, kiro_updated, github_*, idle_* (idle.go) ...}
//   META#workspaces {n}                                       claimed workspaces, capped at WORKSPACE_CAP
//   SEEN#<email>    {email, sso_seen, sso_groups, sso_groups_seen} an SSO visitor without a workspace (admin Groups page)
//   WS#<id>#<name>  {email, user, name, ws_atespace, ws_actor, ws_status, ws_updated, ws_detail, persona, orchestrator, bedrock, idle_* (idle.go)}
//                   an admin's extra workspace (extra.go): actor <name> in u-<id>; USER#<id> lists the names in extra_ws
//   NAME#<name>     {user}                                    an extra workspace name, unique across users (it is a hostname)
// and one request-log row per create/pair in the requests table (pk USER#<id>, sk <time>#<action>, 90-day TTL).

import (
	"context"
	"errors"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb/types"
)

const (
	statusCreating = "creating"
	statusReady    = "ready"
	statusFailed   = "failed"
	// statusUpdating is set by scripts/workspace.py, or by the gateway for a user's own update (dashboard.go), while it
	// suspends and repoints the actor (ws_detail: the step);
	// the gateway shows a status page instead of proxying, so a reconnect can't resume the actor mid-update.
	statusUpdating = "updating"
	statusDeleted  = "deleted" // an extra workspace that was deleted; its record stays (no DeleteItem in IAM)
	actorName      = "workspace"
	// An "updating" record older than this is a script that died before setting it back; serve the workspace again.
	staleUpdate = 30 * time.Minute
)

var (
	errFull      = errors.New("workspace cap reached")
	errNameTaken = errors.New("workspace name taken")
)

type workspace struct {
	workspaceConfig
	User    string // USER#<User>; atespace u-<User>
	Name    string // an extra workspace's name (extra.go); "" for the user's main workspace
	Email   string // the owner's SSO email
	Ref     actorRef
	Status  string
	Detail  string
	Persona string // template the workspace was created from (persona.go); defaultPersona when never recorded
	Groups  string // the user's SSO groups when last seen (groupList); "" before the first visit that recorded them
	Updated time.Time
	// Saved git identity (empty: never saved) and the GitHub account it defaults to.
	GitName, GitEmail, GitHubLogin string
	GitHubID                       int64
	BobKeySaved                    time.Time     // when the Bob API key was saved (bob.go); zero: none
	KiroKeySaved                   time.Time     // when the Kiro API key was saved (kiro.go); zero: none
	OpenRouterKeySaved             time.Time     // when the OpenRouter API key was saved (openrouter.go); zero: none
	AnthropicKeySaved              time.Time     // when the Anthropic API key was saved (anthropic.go); zero: none
	OpenAIKeySaved                 time.Time     // when the OpenAI API key was saved (openai.go); zero: none
	IdleTimeout                    time.Duration // the user's idle timeout (idle.go); 0: IDLE_TIMEOUT
	DailyLimitUSD                  float64       // the user's Bedrock daily limit (bedrock-finops-proxy); 0: the default
	IdleSuspended                  time.Time     // last idle suspend; zero: never
	SSOSeen                        time.Time     // last corporate SSO visit (oauth2-proxy); zero: never recorded
	// SSH authorized_keys metadata (ssh_keys.go); manual keys live KMS-encrypted in ssh_keys_ct.
	SSHGitHubPull  bool
	SSHManualFPs   []string
	SSHGitHubFPs   []string
	SSHKeysCount   int
	SSHKeysUpdated time.Time
	SSHKeysSyncAt  time.Time
	SSHKeysPending bool
	SSHAccess      string // an admin's switch for this user (ssh_policy.go): sshUserOn, sshUserOff, "" follows their groups
	// Extras are the names of the user's extra workspaces (USER# extra_ws); read each with registry.Extra.
	Extras []string
}

type requestLog struct {
	User, Email, Action, Result, Detail string
	Ref                                 actorRef
	WorkerPod, Node                     string
}

type registry interface {
	Lookup(ctx context.Context, email string) (*workspace, error)    // nil, nil: no workspace
	LookupUser(ctx context.Context, user string) (*workspace, error) // by USER#<user>; nil, nil: none
	// Claim reserves a workspace for email (new = true), or returns the one it already has.
	// persona is stored for a new workspace only; an existing one keeps its own.
	Claim(ctx context.Context, email, persona string, cfg workspaceConfig) (ws *workspace, isNew bool, err error)
	// Retry moves a failed (or stale creating) workspace back to creating; false if someone else already did.
	Retry(ctx context.Context, user string, staleBefore time.Time) (bool, error)
	SetStatus(ctx context.Context, user, status, detail string) error
	// BeginUpdate marks the user's workspace name ("" the main one) updating with detail, only while it is ready (or
	// updating since before staleBefore: an update whose replica died). False: it isn't, e.g. a second click got there first.
	BeginUpdate(ctx context.Context, user, name, detail string, staleBefore time.Time) (bool, error)
	FinishUpdate(ctx context.Context, user, name, ui string, switching bool) error
	SetGitIdentity(ctx context.Context, user, name, email string) error
	// SetGroups records the user's SSO groups (a groupList) for the admin page.
	SetGroups(ctx context.Context, user, groups string) error
	// SetIdleTimeout saves the user's idle timeout; 0 goes back to the default.
	SetIdleTimeout(ctx context.Context, user string, d time.Duration) error
	// SetSSOSeen records the user's latest corporate SSO visit (at most once per hour; idle.go).
	SetSSOSeen(ctx context.Context, user string, at time.Time) error
	// SetVisitorSeen records an SSO visit by email, which has no workspace, and its groups (a groupList; "": not sent).
	SetVisitorSeen(ctx context.Context, email, groups string, at time.Time) error
	// ClaimExtra reserves name (validWorkspaceName) for owner's new extra workspace with persona: errNameTaken, errFull.
	ClaimExtra(ctx context.Context, owner *workspace, name, persona string, cfg workspaceConfig) (*workspace, error)
	// Extra reads owner's extra workspace name; nil, nil when there is none (or it was deleted).
	Extra(ctx context.Context, owner *workspace, name string) (*workspace, error)
	SetExtraStatus(ctx context.Context, user, name, status, detail string) error
	// DeleteExtra marks it deleted and releases its name and its WORKSPACE_CAP slot.
	DeleteExtra(ctx context.Context, user, name string) error
	Log(ctx context.Context, e requestLog) error
}

var notLabel = regexp.MustCompile(`[^a-z0-9]+`)

// userIDs are the candidate ids for email: its local part as a DNS label ("jane.doe" -> "jane-doe"), then -2 .. -9
// when another address already owns that id (a.b@ and a-b@ map to the same label).
func userIDs(email string) []string {
	local, _, _ := strings.Cut(email, "@")
	base := strings.Trim(notLabel.ReplaceAllString(strings.ToLower(local), "-"), "-")
	if len(base) > 50 { // "u-" + base + "-9" stays well inside a 63-char label
		base = strings.TrimRight(base[:50], "-")
	}
	if base == "" {
		base = "user"
	}
	ids := []string{base}
	for i := 2; i <= 9; i++ {
		ids = append(ids, base+"-"+strconv.Itoa(i))
	}
	return ids
}

type registryDDB interface {
	GetItem(context.Context, *dynamodb.GetItemInput, ...func(*dynamodb.Options)) (*dynamodb.GetItemOutput, error)
	PutItem(context.Context, *dynamodb.PutItemInput, ...func(*dynamodb.Options)) (*dynamodb.PutItemOutput, error)
	UpdateItem(context.Context, *dynamodb.UpdateItemInput, ...func(*dynamodb.Options)) (*dynamodb.UpdateItemOutput, error)
	TransactWriteItems(context.Context, *dynamodb.TransactWriteItemsInput, ...func(*dynamodb.Options)) (*dynamodb.TransactWriteItemsOutput, error)
}

type ddbRegistry struct {
	ddb            registryDDB
	users, reqs    string
	limit          int
	now            func() time.Time
	requestLogDays int
}

func s(v string) types.AttributeValue { return &types.AttributeValueMemberS{Value: v} }
func n(v int64) types.AttributeValue {
	return &types.AttributeValueMemberN{Value: strconv.FormatInt(v, 10)}
}
func key(pk string) map[string]types.AttributeValue {
	return map[string]types.AttributeValue{"pk": s(pk)}
}

func str(item map[string]types.AttributeValue, k string) string {
	if v, ok := item[k].(*types.AttributeValueMemberS); ok {
		return v.Value
	}
	return ""
}

func num(item map[string]types.AttributeValue, k string) int64 {
	v, _ := item[k].(*types.AttributeValueMemberN)
	if v == nil {
		return 0
	}
	i, _ := strconv.ParseInt(v.Value, 10, 64)
	return i
}

func (d *ddbRegistry) Lookup(ctx context.Context, email string) (*workspace, error) {
	e, err := d.ddb.GetItem(ctx, &dynamodb.GetItemInput{TableName: &d.users, Key: key("EMAIL#" + email), ConsistentRead: aws.Bool(true)})
	if err != nil || e.Item == nil {
		return nil, err
	}
	user := str(e.Item, "user")
	ws, owner, err := d.user(ctx, user)
	if err == nil && (ws == nil || owner != email) {
		return nil, errors.New("registry: EMAIL#" + email + " points at USER#" + user + ", which does not point back")
	}
	return ws, err
}

func (d *ddbRegistry) LookupUser(ctx context.Context, user string) (*workspace, error) {
	ws, _, err := d.user(ctx, user)
	return ws, err
}

// user reads USER#<user> and the email that owns it; nil, "", nil when there is no such item.
func (d *ddbRegistry) user(ctx context.Context, user string) (*workspace, string, error) {
	u, err := d.ddb.GetItem(ctx, &dynamodb.GetItemInput{TableName: &d.users, Key: key("USER#" + user), ConsistentRead: aws.Bool(true)})
	if err != nil || u.Item == nil || str(u.Item, "email") == "" { // no email: GitHub attributes only, never claimed
		return nil, "", err
	}
	ws := &workspace{User: user, Email: str(u.Item, "email"), Ref: actorRef{str(u.Item, "ws_atespace"), str(u.Item, "ws_actor")},
		Status: str(u.Item, "ws_status"), Detail: str(u.Item, "ws_detail"),
		workspaceConfig: readConfig(u.Item), Persona: str(u.Item, "persona"), Groups: str(u.Item, "sso_groups"), GitName: str(u.Item, "git_name"), GitEmail: str(u.Item, "git_email"), GitHubLogin: str(u.Item, "github_login"),
		GitHubID: num(u.Item, "github_id")}
	ws.Updated = time.Unix(num(u.Item, "ws_updated"), 0)
	ws.IdleTimeout = time.Duration(num(u.Item, "idle_timeout_min")) * time.Minute
	ws.DailyLimitUSD = numF(u.Item, "daily_limit_usd")
	ws.IdleSuspended = unix(u.Item, "idle_suspended")
	ws.SSOSeen = unix(u.Item, "sso_seen")
	ws.SSHGitHubPull = boolAttr(u.Item, "ssh_github_pull")
	ws.SSHManualFPs = splitCSV(str(u.Item, "ssh_manual_fps"))
	ws.SSHGitHubFPs = splitCSV(str(u.Item, "ssh_github_fps"))
	ws.SSHKeysCount = int(num(u.Item, "ssh_keys_count"))
	ws.SSHKeysUpdated = unix(u.Item, "ssh_keys_updated")
	ws.SSHKeysSyncAt = unix(u.Item, "ssh_keys_sync_at")
	ws.SSHKeysPending = boolAttr(u.Item, "ssh_keys_pending")
	ws.SSHAccess = str(u.Item, "ssh_access")
	if v, ok := u.Item["extra_ws"].(*types.AttributeValueMemberSS); ok {
		ws.Extras = append([]string(nil), v.Value...)
		sort.Strings(ws.Extras)
	}
	if _, ok := u.Item["bob_ct"]; ok {
		ws.BobKeySaved = time.Unix(num(u.Item, "bob_updated"), 0)
	}
	if _, ok := u.Item["kiro_ct"]; ok {
		ws.KiroKeySaved = time.Unix(num(u.Item, "kiro_updated"), 0)
	}
	if _, ok := u.Item["openrouter_ct"]; ok {
		ws.OpenRouterKeySaved = time.Unix(num(u.Item, "openrouter_updated"), 0)
	}
	if _, ok := u.Item["anthropic_ct"]; ok {
		ws.AnthropicKeySaved = time.Unix(num(u.Item, "anthropic_updated"), 0)
	}
	if _, ok := u.Item["openai_ct"]; ok {
		ws.OpenAIKeySaved = time.Unix(num(u.Item, "openai_updated"), 0)
	}
	if ws.Status == statusUpdating && d.now().Sub(ws.Updated) > staleUpdate {
		ws.Status = statusReady
	}
	if ws.Persona == "" { // created before personas existed
		ws.Persona = defaultPersona
	}
	if !dnsLabel.MatchString(ws.Ref.atespace) || !dnsLabel.MatchString(ws.Ref.name) {
		return nil, "", errors.New("registry: USER#" + user + " has no valid ws_atespace/ws_actor")
	}
	return ws, str(u.Item, "email"), nil
}

func (d *ddbRegistry) Claim(ctx context.Context, email, persona string, cfg workspaceConfig) (*workspace, bool, error) {
	now := d.now().Unix()
	for _, id := range userIDs(email) {
		ws := &workspace{User: id, Ref: actorRef{"u-" + id, actorName}, Status: statusCreating, Persona: persona, workspaceConfig: cfg, Updated: time.Unix(now, 0)}
		_, err := d.ddb.TransactWriteItems(ctx, &dynamodb.TransactWriteItemsInput{TransactItems: []types.TransactWriteItem{
			{Put: &types.Put{TableName: &d.users, Item: map[string]types.AttributeValue{"pk": s("EMAIL#" + email), "user": s(id), "created": n(now)},
				ConditionExpression: aws.String("attribute_not_exists(pk)")}},
			{Update: &types.Update{TableName: &d.users, Key: key("USER#" + id),
				UpdateExpression:          aws.String("SET email = :e, ws_atespace = :a, ws_actor = :n, ws_status = :st, ws_updated = :now, persona = :p, orchestrator = :ui, bedrock = :br"),
				ConditionExpression:       aws.String("attribute_not_exists(email)"),
				ExpressionAttributeValues: map[string]types.AttributeValue{":e": s(email), ":a": s(ws.Ref.atespace), ":n": s(ws.Ref.name), ":st": s(statusCreating), ":now": n(now), ":p": s(persona), ":ui": s(cfg.Orchestrator), ":br": &types.AttributeValueMemberBOOL{Value: cfg.Bedrock}}}},
			{Update: &types.Update{TableName: &d.users, Key: key("META#workspaces"),
				UpdateExpression:          aws.String("SET n = if_not_exists(n, :zero) + :one"),
				ConditionExpression:       aws.String("attribute_not_exists(n) OR n < :cap"),
				ExpressionAttributeValues: map[string]types.AttributeValue{":zero": n(0), ":one": n(1), ":cap": n(int64(d.limit))}}},
		}})
		var tc *types.TransactionCanceledException
		if !errors.As(err, &tc) {
			return ws, err == nil, err
		}
		failed := func(i int) bool {
			return i < len(tc.CancellationReasons) && aws.ToString(tc.CancellationReasons[i].Code) == "ConditionalCheckFailed"
		}
		switch {
		case failed(0): // this email already has one (e.g. a double click, or another replica)
			ws, err := d.Lookup(ctx, email)
			return ws, false, err
		case failed(2):
			return nil, false, errFull
		case failed(1):
			continue // id owned by another address
		}
		return nil, false, err
	}
	return nil, false, errors.New("registry: no free user id for " + email)
}

func (d *ddbRegistry) Retry(ctx context.Context, user string, staleBefore time.Time) (bool, error) {
	_, err := d.ddb.UpdateItem(ctx, &dynamodb.UpdateItemInput{TableName: &d.users, Key: key("USER#" + user),
		UpdateExpression:    aws.String("SET ws_status = :creating, ws_updated = :now REMOVE ws_detail"),
		ConditionExpression: aws.String("ws_status = :failed OR (ws_status = :creating AND ws_updated < :stale)"),
		ExpressionAttributeValues: map[string]types.AttributeValue{":creating": s(statusCreating), ":failed": s(statusFailed),
			":now": n(d.now().Unix()), ":stale": n(staleBefore.Unix())}})
	var cf *types.ConditionalCheckFailedException
	if errors.As(err, &cf) {
		return false, nil
	}
	return err == nil, err
}

func (d *ddbRegistry) SetStatus(ctx context.Context, user, status, detail string) error {
	_, err := d.ddb.UpdateItem(ctx, &dynamodb.UpdateItemInput{TableName: &d.users, Key: key("USER#" + user),
		UpdateExpression:          aws.String("SET ws_status = :st, ws_updated = :now, ws_detail = :d"),
		ConditionExpression:       aws.String("attribute_exists(email)"),
		ExpressionAttributeValues: map[string]types.AttributeValue{":st": s(status), ":now": n(d.now().Unix()), ":d": s(detail)}})
	return err
}

func (d *ddbRegistry) BeginUpdate(ctx context.Context, user, name, detail string, staleBefore time.Time) (bool, error) {
	k := "USER#" + user
	if name != "" {
		k = extraKey(user, name)
	}
	_, err := d.ddb.UpdateItem(ctx, &dynamodb.UpdateItemInput{TableName: &d.users, Key: key(k),
		UpdateExpression:    aws.String("SET ws_status = :updating, ws_updated = :now, ws_detail = :d"),
		ConditionExpression: aws.String("attribute_exists(email) AND (ws_status = :ready OR (ws_status = :updating AND ws_updated < :stale))"),
		ExpressionAttributeValues: map[string]types.AttributeValue{":updating": s(statusUpdating), ":ready": s(statusReady),
			":now": n(d.now().Unix()), ":d": s(detail), ":stale": n(staleBefore.Unix())}})
	var cf *types.ConditionalCheckFailedException
	if errors.As(err, &cf) {
		return false, nil
	}
	return err == nil, err
}

func (d *ddbRegistry) SetGitIdentity(ctx context.Context, user, name, email string) error {
	_, err := d.ddb.UpdateItem(ctx, &dynamodb.UpdateItemInput{TableName: &d.users, Key: key("USER#" + user),
		UpdateExpression:          aws.String("SET git_name = :n, git_email = :e"),
		ConditionExpression:       aws.String("attribute_exists(email)"),
		ExpressionAttributeValues: map[string]types.AttributeValue{":n": s(name), ":e": s(email)}})
	return err
}

func (d *ddbRegistry) SetGroups(ctx context.Context, user, groups string) error {
	_, err := d.ddb.UpdateItem(ctx, &dynamodb.UpdateItemInput{TableName: &d.users, Key: key("USER#" + user),
		UpdateExpression:          aws.String("SET sso_groups = :g, sso_groups_seen = :t"),
		ConditionExpression:       aws.String("attribute_exists(email)"),
		ExpressionAttributeValues: map[string]types.AttributeValue{":g": s(groups), ":t": n(d.now().Unix())}})
	return err
}

func (d *ddbRegistry) SetIdleTimeout(ctx context.Context, user string, t time.Duration) error {
	in := &dynamodb.UpdateItemInput{TableName: &d.users, Key: key("USER#" + user),
		UpdateExpression: aws.String("REMOVE idle_timeout_min"), ConditionExpression: aws.String("attribute_exists(email)")}
	if t > 0 {
		in.UpdateExpression = aws.String("SET idle_timeout_min = :m")
		in.ExpressionAttributeValues = map[string]types.AttributeValue{":m": n(int64(t / time.Minute))}
	}
	_, err := d.ddb.UpdateItem(ctx, in)
	return err
}

func (d *ddbRegistry) SetSSOSeen(ctx context.Context, user string, at time.Time) error {
	_, err := d.ddb.UpdateItem(ctx, &dynamodb.UpdateItemInput{
		TableName:                 &d.users,
		Key:                       key("USER#" + user),
		UpdateExpression:          aws.String("SET sso_seen = :t"),
		ConditionExpression:       aws.String("attribute_exists(email)"),
		ExpressionAttributeValues: map[string]types.AttributeValue{":t": n(at.Unix())},
	})
	return err
}

func (d *ddbRegistry) SetVisitorSeen(ctx context.Context, email, groups string, at time.Time) error {
	in := &dynamodb.UpdateItemInput{TableName: &d.users, Key: key("SEEN#" + email),
		UpdateExpression:          aws.String("SET email = :e, sso_seen = :t"),
		ExpressionAttributeValues: map[string]types.AttributeValue{":e": s(email), ":t": n(at.Unix())}}
	if groups != "" {
		in.UpdateExpression = aws.String("SET email = :e, sso_seen = :t, sso_groups = :g, sso_groups_seen = :t")
		in.ExpressionAttributeValues[":g"] = s(groups)
	}
	_, err := d.ddb.UpdateItem(ctx, in)
	return err
}

func extraKey(user, name string) string { return "WS#" + user + "#" + name }

func (d *ddbRegistry) ClaimExtra(ctx context.Context, owner *workspace, name, persona string, cfg workspaceConfig) (*workspace, error) {
	now := d.now().Unix()
	ws := &workspace{User: owner.User, Email: owner.Email, Name: name, Ref: actorRef{owner.Ref.atespace, name}, Status: statusCreating,
		Persona: persona, workspaceConfig: cfg, Updated: time.Unix(now, 0)}
	_, err := d.ddb.TransactWriteItems(ctx, &dynamodb.TransactWriteItemsInput{TransactItems: []types.TransactWriteItem{
		{Update: &types.Update{TableName: &d.users, Key: key("NAME#" + name), // a deleted workspace's name is free again
			UpdateExpression: aws.String("SET #u = :u"), ConditionExpression: aws.String("attribute_not_exists(#u)"),
			ExpressionAttributeNames: map[string]string{"#u": "user"}, ExpressionAttributeValues: map[string]types.AttributeValue{":u": s(owner.User)}}},
		{Put: &types.Put{TableName: &d.users, Item: map[string]types.AttributeValue{"pk": s(extraKey(owner.User, name)),
			"email": s(owner.Email), "user": s(owner.User), "name": s(name), "ws_atespace": s(ws.Ref.atespace), "ws_actor": s(name),
			"ws_status": s(statusCreating), "ws_updated": n(now), "persona": s(persona), "orchestrator": s(cfg.Orchestrator), "bedrock": &types.AttributeValueMemberBOOL{Value: cfg.Bedrock}},
			ConditionExpression:       aws.String("attribute_not_exists(pk) OR ws_status = :deleted"),
			ExpressionAttributeValues: map[string]types.AttributeValue{":deleted": s(statusDeleted)}}},
		{Update: &types.Update{TableName: &d.users, Key: key("USER#" + owner.User),
			UpdateExpression: aws.String("ADD extra_ws :n"), ConditionExpression: aws.String("attribute_exists(email)"),
			ExpressionAttributeValues: map[string]types.AttributeValue{":n": &types.AttributeValueMemberSS{Value: []string{name}}}}},
		{Update: &types.Update{TableName: &d.users, Key: key("META#workspaces"),
			UpdateExpression:          aws.String("SET n = if_not_exists(n, :zero) + :one"),
			ConditionExpression:       aws.String("attribute_not_exists(n) OR n < :cap"),
			ExpressionAttributeValues: map[string]types.AttributeValue{":zero": n(0), ":one": n(1), ":cap": n(int64(d.limit))}}},
	}})
	var tc *types.TransactionCanceledException
	if errors.As(err, &tc) {
		failed := func(i int) bool {
			return i < len(tc.CancellationReasons) && aws.ToString(tc.CancellationReasons[i].Code) == "ConditionalCheckFailed"
		}
		switch {
		case failed(0), failed(1):
			return nil, errNameTaken
		case failed(3):
			return nil, errFull
		}
	}
	if err != nil {
		return nil, err
	}
	return ws, nil
}

func (d *ddbRegistry) Extra(ctx context.Context, owner *workspace, name string) (*workspace, error) {
	it, err := d.ddb.GetItem(ctx, &dynamodb.GetItemInput{TableName: &d.users, Key: key(extraKey(owner.User, name)), ConsistentRead: aws.Bool(true)})
	if err != nil || it.Item == nil || str(it.Item, "ws_status") == statusDeleted {
		return nil, err
	}
	ws := &workspace{User: owner.User, Email: owner.Email, Name: name, Ref: actorRef{str(it.Item, "ws_atespace"), str(it.Item, "ws_actor")},
		Status: str(it.Item, "ws_status"), Detail: str(it.Item, "ws_detail"), workspaceConfig: readConfig(it.Item), Persona: str(it.Item, "persona"),
		Updated: unix(it.Item, "ws_updated"), IdleSuspended: unix(it.Item, "idle_suspended")}
	if ws.Status == statusUpdating && d.now().Sub(ws.Updated) > staleUpdate {
		ws.Status = statusReady
	}
	if ws.Persona == "" {
		ws.Persona = defaultPersona
	}
	if ws.Ref.atespace != owner.Ref.atespace || !dnsLabel.MatchString(ws.Ref.name) {
		return nil, errors.New("registry: " + extraKey(owner.User, name) + " is not in its owner's atespace")
	}
	return ws, nil
}

func (d *ddbRegistry) SetExtraStatus(ctx context.Context, user, name, status, detail string) error {
	_, err := d.ddb.UpdateItem(ctx, &dynamodb.UpdateItemInput{TableName: &d.users, Key: key(extraKey(user, name)),
		UpdateExpression:    aws.String("SET ws_status = :st, ws_updated = :now, ws_detail = :d"),
		ConditionExpression: aws.String("attribute_exists(email) AND ws_status <> :deleted"),
		ExpressionAttributeValues: map[string]types.AttributeValue{":st": s(status), ":now": n(d.now().Unix()), ":d": s(detail),
			":deleted": s(statusDeleted)}})
	return err
}

func (d *ddbRegistry) DeleteExtra(ctx context.Context, user, name string) error {
	_, err := d.ddb.TransactWriteItems(ctx, &dynamodb.TransactWriteItemsInput{TransactItems: []types.TransactWriteItem{
		{Update: &types.Update{TableName: &d.users, Key: key(extraKey(user, name)),
			UpdateExpression:          aws.String("SET ws_status = :deleted, ws_updated = :now REMOVE idle_awake_since, idle_wake_at"),
			ConditionExpression:       aws.String("attribute_exists(email) AND ws_status <> :deleted"),
			ExpressionAttributeValues: map[string]types.AttributeValue{":deleted": s(statusDeleted), ":now": n(d.now().Unix())}}},
		{Update: &types.Update{TableName: &d.users, Key: key("NAME#" + name),
			UpdateExpression: aws.String("REMOVE #u"), ConditionExpression: aws.String("#u = :u"),
			ExpressionAttributeNames: map[string]string{"#u": "user"}, ExpressionAttributeValues: map[string]types.AttributeValue{":u": s(user)}}},
		{Update: &types.Update{TableName: &d.users, Key: key("USER#" + user), UpdateExpression: aws.String("DELETE extra_ws :n"),
			ExpressionAttributeValues: map[string]types.AttributeValue{":n": &types.AttributeValueMemberSS{Value: []string{name}}}}},
		{Update: &types.Update{TableName: &d.users, Key: key("META#workspaces"), UpdateExpression: aws.String("SET n = n - :one"),
			ConditionExpression: aws.String("n > :zero"), ExpressionAttributeValues: map[string]types.AttributeValue{":one": n(1), ":zero": n(0)}}},
	}})
	return err
}

func (d *ddbRegistry) Log(ctx context.Context, e requestLog) error {
	now := d.now()
	item := map[string]types.AttributeValue{
		"pk": s("USER#" + e.User), "sk": s(now.UTC().Format(time.RFC3339Nano) + "#" + e.Action),
		"email": s(e.Email), "action": s(e.Action), "result": s(e.Result),
		"atespace": s(e.Ref.atespace), "actor": s(e.Ref.name),
		"ttl": n(now.Add(time.Duration(d.requestLogDays) * 24 * time.Hour).Unix()),
	}
	for k, v := range map[string]string{"detail": e.Detail, "worker_pod": e.WorkerPod, "node": e.Node} {
		if v != "" {
			item[k] = s(v)
		}
	}
	_, err := d.ddb.PutItem(ctx, &dynamodb.PutItemInput{TableName: &d.reqs, Item: item})
	return err
}

func readConfig(item map[string]types.AttributeValue) workspaceConfig {
	ui := str(item, "orchestrator")
	if ui == "" {
		ui = "quark"
		if str(item, "persona") == "t3" {
			ui = "t3"
		}
	}
	return workspaceConfig{Orchestrator: ui, Bedrock: boolAttr(item, "bedrock")}
}

// Publish the new orchestrator and ready status together, only after the actor was repointed.
func (d *ddbRegistry) FinishUpdate(ctx context.Context, user, name, ui string, switching bool) error {
	k := "USER#" + user
	if name != "" {
		k = extraKey(user, name)
	}
	expr := "SET orchestrator = :ui, ws_status = :ready, ws_updated = :now, ws_detail = :empty"
	if switching {
		// A suspended app's deadline belongs only to that app.
		expr += " REMOVE idle_wake_at"
	}
	_, err := d.ddb.UpdateItem(ctx, &dynamodb.UpdateItemInput{TableName: &d.users, Key: key(k),
		UpdateExpression:          aws.String(expr),
		ConditionExpression:       aws.String("ws_status = :updating"),
		ExpressionAttributeValues: map[string]types.AttributeValue{":ui": s(ui), ":ready": s(statusReady), ":updating": s(statusUpdating), ":now": n(d.now().Unix()), ":empty": s("")}})
	return err
}
