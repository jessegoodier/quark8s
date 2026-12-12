package main

// Idle suspend: Substrate never suspends an actor by itself, so one gateway
// replica at a time (a lease row in the users table) checks every ready workspace each IDLE_CHECK_EVERY and
// sync-suspends a RUNNING actor whose agents have been quiet for its idle timeout. Open browser tabs don't count:
// Quark reconnects and the router resumes the actor, which restarts the clock.
//
// Quiet means all of:
//   - no Bedrock request in flight (bedrock-finops-proxy's actor:activity key; an in_flight older than staleInFlight is
//     a crashed proxy pod), and the last one ended at least the timeout ago;
//   - no agent run in progress, except one waiting on the user (approval or question: the snapshot keeps the prompt), and
//     the latest orchestrator event, SSH input or editor edit is at least the timeout old (GET /activity on workspace-pairing);
//   - the actor has been running for at least the timeout since this controller first saw it RUNNING
//     (idle_awake_since): Substrate has no resume time, and a resumed actor would otherwise look idle at once.
//
// A probe that fails (older images have no /activity) never suspends. Before suspending it saves the next enabled
// orchestrator deadline (idle_wake_at) and resumes the actor wakeEarly before it, so schedules keep firing.
//
// Eviction (Substrate docs/reference/api-guide.md "Eviction"): when a worker goes away (WorkerPool roll or scale-down,
// node drain), each actor on it gets SIGTERM and has 30 minutes to be suspended, or it is killed and loses everything
// since its last snapshot. The workspace's PID1 traps it without exiting and GET /eviction reports when. The same
// controller polls that for every RUNNING ready workspace each tick, even with idle suspend off, and sync-suspends one
// that got a SIGTERM after its last eviction suspend: right away, or once its Bedrock stream ends, for at most
// evictBedrockWait. A workspace that was working (a Quark run or a Bedrock request in progress) is resumed on another
// worker at once, through the scheduled-wake path, which retries while the pool is full; one that wasn't stays
// suspended until the user comes back or its next scheduled task.
//
// USER#<id> attributes: idle_timeout_min (the user's choice; none: IDLE_TIMEOUT), idle_awake_since, idle_suspended (last
// idle suspend), idle_wake_at, evict_suspended (when the last eviction suspend finished; a SIGTERM before it is handled)
// (unix seconds). META#idle-leader {holder, expires} is the lease.

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb/types"
	ateapi "go.ate.dev/substrate/api/ateapi/v1"
)

const (
	idleLeaseKey   = "META#idle-leader"
	staleInFlight  = time.Hour        // same rule as the admin dashboard (admin.go readRealtime)
	stuckRun       = 6 * time.Hour    // a run "in progress" with no Quark event for this long is stuck, not busy
	scheduledSoon  = 5 * time.Minute  // don't suspend when a scheduled task is due this soon
	wakeEarly      = 2 * time.Minute  // resume this long before a scheduled task
	wakeGiveUp     = time.Hour        // stop retrying a wake (pool full) this long after the task was due
	suspendTimeout = 10 * time.Minute // a sync suspend uploads the snapshot to S3
	idleWorkers    = 4                // workspaces checked at once
	// After a SIGTERM, wait at most this long for a Bedrock stream to end before suspending (a suspend cuts it). Leaves
	// the 30-minute eviction window room for a slow sync suspend (suspendTimeout) and a missed tick.
	evictBedrockWait = 10 * time.Minute
)

// idleChoices are what /quark8s/settings offers, up to IDLE_TIMEOUT_MAX.
var idleChoices = []time.Duration{15 * time.Minute, 30 * time.Minute, time.Hour, 2 * time.Hour, 4 * time.Hour}

type idleConfig struct {
	def           time.Duration // IDLE_TIMEOUT; 0 turns short-term idle suspend off
	max           time.Duration // IDLE_TIMEOUT_MAX, the ceiling for users' choices
	every         time.Duration // IDLE_CHECK_EVERY
	ssoStaleAfter time.Duration // SSO_STALE_AFTER (24h): hard-sleep workspaces without a corporate SSO visit; 0 disables
}

// --- SSO freshness policy (AGENTS.md: Security policies in code: optimize for readability) ---

// isSSOStale reports whether a workspace has exceeded the corporate SSO freshness window.
// Only authenticated corporate SSO visits via oauth2-proxy refresh sso_seen; Bedrock (platform IAM),
// Quark apps and SSH traffic never refresh it.
func isSSOStale(ssoSeen, now time.Time, staleAfter time.Duration) bool {
	if staleAfter <= 0 || ssoSeen.IsZero() {
		return false
	}
	return now.Sub(ssoSeen) > staleAfter
}

// shouldRecordSSOSeen limits DynamoDB writes to roughly one per user per hour.
func shouldRecordSSOSeen(lastSeen, now time.Time) bool {
	return lastSeen.IsZero() || now.Sub(lastSeen) >= time.Hour
}

// timeout is the workspace's idle timeout: the user's choice (0: none) capped at max, else the default.
func (c idleConfig) timeout(user time.Duration) time.Duration {
	if c.def <= 0 {
		return 0
	}
	t := c.def
	if user > 0 {
		t = user
	}
	if c.max > 0 && t > c.max {
		t = c.max
	}
	return t
}

// choices are the timeouts a user may pick.
func (c idleConfig) choices() []time.Duration {
	var out []time.Duration
	for _, d := range idleChoices {
		if c.max <= 0 || d <= c.max {
			out = append(out, d)
		}
	}
	return out
}

func (c idleConfig) allowed(d time.Duration) bool {
	for _, x := range c.choices() {
		if x == d {
			return true
		}
	}
	return false
}

// fmtIdle is "15 min", "1 h", "90 min".
func fmtIdle(d time.Duration) string {
	if d%time.Hour == 0 {
		return strconv.Itoa(int(d/time.Hour)) + " h"
	}
	return strconv.Itoa(int(d/time.Minute)) + " min"
}

// quarkActivity is GET /activity on the workspace endpoint (images/base/rootfs/usr/local/bin/workspace-pairing).
type quarkActivity struct {
	Busy          bool  `json:"busy"`          // a run is in progress and not waiting on the user
	Waiting       bool  `json:"waiting"`       // a run waits on the user (approval, question)
	LastActivity  int64 `json:"lastActivity"`  // newest Quark event, SSH input or editor edit, unix seconds
	NextScheduled int64 `json:"nextScheduled"` // earliest enabled scheduled task, unix seconds; 0: none
}

type bedrockActivity struct {
	InFlight int64
	Last     time.Time
}

type idleWorkspace struct {
	Key         string // the item the idle_* attributes live on: USER#<id>, or WS#<id>#<name> (extra.go)
	User, Email string
	Ref         actorRef
	Status      string
	Timeout     time.Duration // the user's choice (USER#, shared by their extra workspaces); 0: default
	AwakeSince  time.Time
	WakeAt      time.Time
	Evicted     time.Time // when the last eviction suspend finished
	SSOSeen     time.Time // last corporate SSO visit through oauth2-proxy (USER#, shared by their extra workspaces)
}

type idleActors interface {
	ActorState(ctx context.Context, ref actorRef) (ateapi.ActorState, error)
	Suspend(ctx context.Context, ref actorRef) error
	Resume(ctx context.Context, ref actorRef) error
	Activity(ctx context.Context, ref actorRef) (quarkActivity, error)
	// Eviction is when the workspace's PID1 last got SIGTERM (zero: never, or an image without GET /eviction).
	Eviction(ctx context.Context, ref actorRef) (time.Time, error)
}

type idleStore interface {
	// Lease takes or renews the controller lease for holder; false while another replica holds it.
	Lease(ctx context.Context, holder string, until time.Time) (bool, error)
	// Release gives the lease up if holder has it (shutdown).
	Release(ctx context.Context, holder string) error
	Workspaces(ctx context.Context) ([]idleWorkspace, error)
	Bedrock(ctx context.Context, refs []actorRef) (map[actorRef]bedrockActivity, error)
	// MarkAwake starts the idle clock (and drops any pending wake: Quark fires its own schedules while running).
	MarkAwake(ctx context.Context, user string, since time.Time) error
	// MarkAsleep clears the clock of an actor someone else suspended, so its next resume starts it again.
	MarkAsleep(ctx context.Context, user string) error
	// MarkSuspended records an idle suspend and the wake time (zero: none), and clears the clock.
	MarkSuspended(ctx context.Context, user string, at, wake time.Time) error
	ClearWake(ctx context.Context, user string) error
	// MarkEvicted records an eviction suspend that finished at `at`, and the wake time (zero: none); clears the clock.
	MarkEvicted(ctx context.Context, user string, at, wake time.Time) error
	// SeedSSOSeen initializes sso_seen on first sight during rollout so existing users aren't suspended at once.
	SeedSSOSeen(ctx context.Context, user string, at time.Time) error
}

type idleController struct {
	cfg    idleConfig
	store  idleStore
	actors idleActors
	log    func(requestLog)
	holder string
	now    func() time.Time
	// onAwake (may be nil) runs when a workspace is first seen running after a resume.
	onAwake func(ctx context.Context, user string)
}

// run checks every cfg.every until ctx ends, then releases the lease; ticks never overlap.
func (c *idleController) run(ctx context.Context) {
	t := time.NewTicker(c.cfg.every)
	defer t.Stop()
	for {
		c.tick(ctx)
		select {
		case <-ctx.Done():
			rctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
			defer cancel()
			if err := c.store.Release(rctx, c.holder); err != nil {
				slog.Warn("idle lease release", "err", err)
			}
			return
		case <-t.C:
		}
	}
}

func (c *idleController) tick(ctx context.Context) {
	now := c.now()
	// Longer than the slowest tick (a sync suspend), so a second replica never runs one alongside.
	ok, err := c.store.Lease(ctx, c.holder, now.Add(suspendTimeout+2*c.cfg.every))
	if err != nil {
		slog.Error("idle lease", "err", err)
		return
	}
	if !ok {
		return
	}
	all, err := c.store.Workspaces(ctx)
	if err != nil {
		slog.Error("idle workspaces", "err", err)
		return
	}
	var ws []idleWorkspace
	var refs []actorRef
	for _, w := range all {
		if w.Status == statusReady { // creating, failed, updating (scripts/workspace.py owns those): hands off
			ws = append(ws, w)
			refs = append(refs, w.Ref)
		}
	}
	bed, err := c.store.Bedrock(ctx, refs)
	if err != nil { // never suspend without the Bedrock signal
		slog.Error("idle bedrock activity", "err", err)
		return
	}
	sem := make(chan struct{}, idleWorkers)
	var wg sync.WaitGroup
	for _, w := range ws {
		wg.Add(1)
		sem <- struct{}{}
		go func() {
			defer func() { <-sem; wg.Done() }()
			c.check(ctx, w, bed[w.Ref], now)
		}()
	}
	wg.Wait()
}

func (c *idleController) check(ctx context.Context, w idleWorkspace, b bedrockActivity, now time.Time) {
	// Rollout safety: a workspace with no sso_seen yet gets now on first sight so enabling SSO_STALE_AFTER
	// never suspends every active user immediately.
	if c.cfg.ssoStaleAfter > 0 && w.SSOSeen.IsZero() {
		if err := c.store.SeedSSOSeen(ctx, "USER#"+w.User, now); err != nil {
			slog.Warn("idle seed sso_seen", "user", w.User, "err", err)
		}
		w.SSOSeen = now
	}
	ssoStale := isSSOStale(w.SSOSeen, now, c.cfg.ssoStaleAfter)

	st, err := c.actors.ActorState(ctx, w.Ref)
	if err != nil {
		slog.Warn("idle actor state", "user", w.User, "err", err)
		return
	}
	switch st {
	case ateapi.ActorState_ACTOR_STATE_RUNNING:
		if c.evicting(ctx, w, b, now, ssoStale) {
			return
		}
		// Independent 24 h corporate SSO security gate: force-suspend even if Quark is busy or idle suspend is off.
		if ssoStale {
			c.suspendSSOStale(ctx, w, b, now)
			return
		}
		if c.cfg.def <= 0 { // idle suspend off: the controller runs for evictions and SSO staleness only
			return
		}
		if w.AwakeSince.IsZero() { // first look since it (re)started
			if err := c.store.MarkAwake(ctx, w.Key, now); err != nil {
				slog.Warn("idle mark awake", "user", w.User, "err", err)
			}
			if c.onAwake != nil {
				c.onAwake(ctx, w.User)
			}
			return
		}
		c.checkRunning(ctx, w, b, now)
	case ateapi.ActorState_ACTOR_STATE_SUSPENDED:
		if !w.AwakeSince.IsZero() {
			if err := c.store.MarkAsleep(ctx, w.Key); err != nil {
				slog.Warn("idle mark asleep", "user", w.User, "err", err)
			}
		}
		// No scheduled wakes while SSO is stale: only a fresh corporate SSO visit brings the workspace back.
		if !ssoStale && !w.WakeAt.IsZero() && !now.Before(w.WakeAt.Add(-wakeEarly)) {
			c.wake(ctx, w, now)
		}
	}
}

func later(a, b time.Time) time.Time {
	if b.After(a) {
		return b
	}
	return a
}

func (c *idleController) checkRunning(ctx context.Context, w idleWorkspace, b bedrockActivity, now time.Time) {
	timeout := c.cfg.timeout(w.Timeout)
	if timeout <= 0 {
		return
	}
	if b.InFlight > 0 && now.Sub(b.Last) < staleInFlight {
		return // mid-turn: a suspend would cut the Bedrock stream
	}
	quiet := later(w.AwakeSince, b.Last)
	if now.Sub(quiet) < timeout {
		return // decided without probing the workspace
	}
	a, err := c.actors.Activity(ctx, w.Ref)
	if err != nil {
		slog.Warn("idle probe; not suspending", "user", w.User, "err", err)
		return
	}
	quiet = later(quiet, time.Unix(a.LastActivity, 0))
	if a.Busy && now.Sub(quiet) < stuckRun {
		return // a run is working (a long build writes no events, so busy wins over the timeout)
	}
	if now.Sub(quiet) < timeout {
		return
	}
	var next time.Time
	if a.NextScheduled > 0 {
		if next = time.Unix(a.NextScheduled, 0); next.After(now) && next.Sub(now) < scheduledSoon {
			return // it would wake right away
		}
		if !next.After(now) { // overdue: Quark is about to run it or never will; don't wake for it
			next = time.Time{}
		}
	}
	c.suspend(ctx, w, now, quiet, a, next)
}

func (c *idleController) suspend(ctx context.Context, w idleWorkspace, now, quiet time.Time, a quarkActivity, next time.Time) {
	e := requestLog{User: w.User, Email: w.Email, Action: "idle-suspend", Result: "ok", Ref: w.Ref}
	e.Detail = "quiet " + now.Sub(quiet).Round(time.Minute).String()
	if a.Waiting {
		e.Detail += ", waiting for input"
	}
	if !next.IsZero() {
		e.Detail += ", wakes " + next.UTC().Format(time.RFC3339) + " for a scheduled task"
	}
	sctx, cancel := context.WithTimeout(ctx, suspendTimeout)
	defer cancel()
	start := c.now()
	if err := c.actors.Suspend(sctx, w.Ref); err != nil {
		slog.Error("idle suspend", "user", w.User, "err", err)
		e.Result, e.Detail = "failed", err.Error()
		c.log(e)
		return
	}
	if err := c.store.MarkSuspended(ctx, w.Key, now, next); err != nil {
		slog.Error("idle mark suspended", "user", w.User, "err", err)
	}
	slog.Info("idle suspend", "user", w.User, "detail", e.Detail, "took", c.now().Sub(start).Round(time.Millisecond))
	c.log(e)
}

// suspendSSOStale enforces the 24 h corporate SSO hard sleep: suspends even if Quark is busy, waiting at most
// evictBedrockWait after the staleness deadline for an in-flight Bedrock stream to end, and saves no idle_wake_at.
func (c *idleController) suspendSSOStale(ctx context.Context, w idleWorkspace, b bedrockActivity, now time.Time) {
	streaming := b.InFlight > 0 && now.Sub(b.Last) < staleInFlight
	staleSince := w.SSOSeen.Add(c.cfg.ssoStaleAfter)
	if streaming && now.Sub(staleSince) < evictBedrockWait {
		slog.Info("sso-stale suspend: waiting for Bedrock stream", "user", w.User, "sso_seen", w.SSOSeen)
		return
	}
	e := requestLog{
		User: w.User, Email: w.Email, Action: "sso-stale-suspend", Result: "ok", Ref: w.Ref,
		Detail: "sso_seen " + now.Sub(w.SSOSeen).Round(time.Minute).String() + " ago",
	}
	sctx, cancel := context.WithTimeout(ctx, suspendTimeout)
	defer cancel()
	start := c.now()
	if err := c.actors.Suspend(sctx, w.Ref); err != nil {
		slog.Error("sso-stale suspend", "user", w.User, "err", err)
		e.Result, e.Detail = "failed", err.Error()
		c.log(e)
		return
	}
	if err := c.store.MarkSuspended(ctx, w.Key, now, time.Time{}); err != nil {
		slog.Error("sso-stale mark suspended", "user", w.User, "err", err)
	}
	slog.Info("sso-stale suspend", "user", w.User, "detail", e.Detail, "took", c.now().Sub(start).Round(time.Millisecond))
	c.log(e)
}

// evicting handles a SIGTERM to the workspace (see the top of the file); true while one is pending, so the idle checks
// leave the workspace alone.
func (c *idleController) evicting(ctx context.Context, w idleWorkspace, b bedrockActivity, now time.Time, ssoStale bool) bool {
	sig, err := c.actors.Eviction(ctx, w.Ref)
	if err != nil {
		slog.Warn("eviction probe", "user", w.User, "err", err)
		return false
	}
	if sig.IsZero() || !sig.After(w.Evicted) {
		return false // none, or the one already handled (a memory snapshot keeps the workspace's record of it)
	}
	if sig.After(now) {
		sig = now
	}
	streaming := b.InFlight > 0 && now.Sub(b.Last) < staleInFlight
	if streaming && now.Sub(sig) < evictBedrockWait {
		slog.Info("eviction: waiting for the Bedrock stream", "user", w.User, "sigterm", sig)
		return true
	}
	// A failed probe (Quark schema change) only costs the immediate resume.
	a, aerr := c.actors.Activity(ctx, w.Ref)
	busy := !ssoStale && (streaming || (aerr == nil && a.Busy && now.Sub(time.Unix(a.LastActivity, 0)) < stuckRun))
	e := requestLog{User: w.User, Email: w.Email, Action: "evict-suspend", Result: "ok", Ref: w.Ref,
		Detail: "SIGTERM " + now.Sub(sig).Round(time.Second).String() + " ago"}
	var wake time.Time
	switch {
	case ssoStale:
		e.Detail += ", SSO stale: staying asleep"
	case busy:
		e.Detail += ", was working: resuming"
	case aerr == nil && a.NextScheduled > now.Unix():
		wake = time.Unix(a.NextScheduled, 0)
		e.Detail += ", wakes " + wake.UTC().Format(time.RFC3339) + " for a scheduled task"
	}
	sctx, cancel := context.WithTimeout(ctx, suspendTimeout)
	defer cancel()
	start := c.now()
	if err := c.actors.Suspend(sctx, w.Ref); err != nil { // the next tick tries again, until the worker kills it
		slog.Error("eviction suspend", "user", w.User, "err", err)
		e.Result, e.Detail = "failed", err.Error()
		c.log(e)
		return true
	}
	done := c.now()
	if busy {
		wake = done // resumes through wake(), on a worker that is not going away; retried while the pool is full
		if err := c.actors.Resume(ctx, w.Ref); err == nil {
			wake = time.Time{}
		} else {
			slog.Warn("eviction resume; retrying", "user", w.User, "err", err)
			e.Detail += " (pool full? retrying)"
		}
	}
	if err := c.store.MarkEvicted(ctx, w.Key, done, wake); err != nil {
		slog.Error("eviction mark suspended", "user", w.User, "err", err)
	}
	slog.Info("eviction suspend", "user", w.User, "detail", e.Detail, "took", done.Sub(start).Round(time.Millisecond))
	c.log(e)
	return true
}

func (c *idleController) wake(ctx context.Context, w idleWorkspace, now time.Time) {
	e := requestLog{User: w.User, Email: w.Email, Action: "scheduled-wake", Result: "ok", Ref: w.Ref,
		Detail: "due " + w.WakeAt.UTC().Format(time.RFC3339)}
	err := c.actors.Resume(ctx, w.Ref)
	switch {
	case err == nil:
	case now.Sub(w.WakeAt) < wakeGiveUp: // e.g. RESOURCE_EXHAUSTED while the pool is full: next tick tries again
		slog.Warn("scheduled wake; retrying", "user", w.User, "err", err)
		return
	default:
		e.Result, e.Detail = "failed", e.Detail+": "+err.Error()
	}
	if err := c.store.ClearWake(ctx, w.Key); err != nil {
		slog.Error("idle clear wake", "user", w.User, "err", err)
	}
	slog.Info("scheduled wake", "user", w.User, "result", e.Result, "detail", e.Detail)
	c.log(e)
}

// --- DynamoDB ---

type idleDDB interface {
	Scan(context.Context, *dynamodb.ScanInput, ...func(*dynamodb.Options)) (*dynamodb.ScanOutput, error)
	BatchGetItem(context.Context, *dynamodb.BatchGetItemInput, ...func(*dynamodb.Options)) (*dynamodb.BatchGetItemOutput, error)
	PutItem(context.Context, *dynamodb.PutItemInput, ...func(*dynamodb.Options)) (*dynamodb.PutItemOutput, error)
	UpdateItem(context.Context, *dynamodb.UpdateItemInput, ...func(*dynamodb.Options)) (*dynamodb.UpdateItemOutput, error)
}

type ddbIdleStore struct {
	ddb             idleDDB
	users, realtime string
	now             func() time.Time
}

func (d *ddbIdleStore) Lease(ctx context.Context, holder string, until time.Time) (bool, error) {
	_, err := d.ddb.PutItem(ctx, &dynamodb.PutItemInput{TableName: &d.users,
		Item:                      map[string]types.AttributeValue{"pk": s(idleLeaseKey), "holder": s(holder), "expires": n(until.Unix())},
		ConditionExpression:       aws.String("attribute_not_exists(pk) OR #e < :now OR #h = :me"),
		ExpressionAttributeNames:  map[string]string{"#e": "expires", "#h": "holder"},
		ExpressionAttributeValues: map[string]types.AttributeValue{":now": n(d.now().Unix()), ":me": s(holder)}})
	var cf *types.ConditionalCheckFailedException
	if errors.As(err, &cf) {
		return false, nil
	}
	return err == nil, err
}

func (d *ddbIdleStore) Release(ctx context.Context, holder string) error {
	// Expire rather than delete: the gateway's IAM has UpdateItem on users, not DeleteItem (github.tf).
	_, err := d.ddb.UpdateItem(ctx, &dynamodb.UpdateItemInput{TableName: &d.users, Key: key(idleLeaseKey),
		UpdateExpression:          aws.String("SET #e = :zero"),
		ConditionExpression:       aws.String("#h = :me"),
		ExpressionAttributeNames:  map[string]string{"#e": "expires", "#h": "holder"},
		ExpressionAttributeValues: map[string]types.AttributeValue{":zero": n(0), ":me": s(holder)}})
	var cf *types.ConditionalCheckFailedException
	if errors.As(err, &cf) {
		return nil // someone else's, or none
	}
	return err
}

func (d *ddbIdleStore) Workspaces(ctx context.Context) ([]idleWorkspace, error) {
	pe, names := proj("pk", "email", "user", "ws_atespace", "ws_actor", "ws_status", "idle_timeout_min", "idle_awake_since",
		"idle_wake_at", "evict_suspended", "sso_seen")
	in := &dynamodb.ScanInput{TableName: &d.users, ProjectionExpression: pe, ExpressionAttributeNames: names}
	var out, extras []idleWorkspace
	owners := map[string]idleWorkspace{} // USER#<id> by id, for its extra workspaces' timeout and SSO freshness
	for range maxPages {
		page, err := d.ddb.Scan(ctx, in)
		if err != nil {
			return nil, err
		}
		for _, it := range page.Items {
			pk := str(it, "pk")
			ref := actorRef{str(it, "ws_atespace"), str(it, "ws_actor")}
			extra := strings.HasPrefix(pk, "WS#")
			if (!strings.HasPrefix(pk, "USER#") && !extra) || str(it, "email") == "" || !dnsLabel.MatchString(ref.atespace) || !dnsLabel.MatchString(ref.name) {
				continue
			}
			w := idleWorkspace{Key: pk, User: strings.TrimPrefix(pk, "USER#"), Email: str(it, "email"), Ref: ref,
				Status: str(it, "ws_status"), Timeout: time.Duration(num(it, "idle_timeout_min")) * time.Minute,
				AwakeSince: unix(it, "idle_awake_since"), WakeAt: unix(it, "idle_wake_at"), Evicted: unix(it, "evict_suspended"),
				SSOSeen: unix(it, "sso_seen")}
			if extra {
				w.User = str(it, "user")
				extras = append(extras, w)
				continue
			}
			owners[w.User] = w
			out = append(out, w)
		}
		if len(page.LastEvaluatedKey) == 0 {
			for _, w := range extras {
				o, ok := owners[w.User]
				if !ok || o.Ref.atespace != w.Ref.atespace { // no owner: not ours to manage
					continue
				}
				w.Timeout, w.SSOSeen = o.Timeout, o.SSOSeen
				out = append(out, w)
			}
			return out, nil
		}
		in.ExclusiveStartKey = page.LastEvaluatedKey
	}
	return nil, fmt.Errorf("more than %d pages", maxPages)
}

// Bedrock reads bedrock-finops-proxy's activity keys (its store.go); a missing key is no activity. No realtime table
// (idle suspend off and no REALTIME_TABLE): none.
func (d *ddbIdleStore) Bedrock(ctx context.Context, refs []actorRef) (map[actorRef]bedrockActivity, error) {
	if d.realtime == "" {
		return map[actorRef]bedrockActivity{}, nil
	}
	keys := map[string]actorRef{}
	var pending []map[string]types.AttributeValue
	for _, r := range refs {
		k := "actor:activity:" + r.atespace + "/" + r.name
		keys[k] = r
		pending = append(pending, key(k))
	}
	out := map[actorRef]bedrockActivity{}
	pe, names := proj("pk", "in_flight", "last_ts")
	for tries := 0; len(pending) > 0; tries++ {
		if tries == 5 {
			return nil, fmt.Errorf("%d keys still unprocessed", len(pending))
		}
		batch := pending[:min(len(pending), 100)]
		res, err := d.ddb.BatchGetItem(ctx, &dynamodb.BatchGetItemInput{RequestItems: map[string]types.KeysAndAttributes{
			d.realtime: {Keys: batch, ProjectionExpression: pe, ExpressionAttributeNames: names}}})
		if err != nil {
			return nil, err
		}
		pending = append(pending[len(batch):], res.UnprocessedKeys[d.realtime].Keys...)
		for _, it := range res.Responses[d.realtime] {
			if r, ok := keys[str(it, "pk")]; ok {
				out[r] = bedrockActivity{InFlight: num(it, "in_flight"), Last: unix(it, "last_ts")}
			}
		}
	}
	return out, nil
}

// update applies expr to the workspace item pk: USER#<id>, or WS#<id>#<name> for an extra workspace.
func (d *ddbIdleStore) update(ctx context.Context, pk, expr string, vals map[string]types.AttributeValue) error {
	return d.updateCond(ctx, pk, expr, "attribute_exists(email)", vals)
}

func (d *ddbIdleStore) updateCond(ctx context.Context, pk, expr, cond string, vals map[string]types.AttributeValue) error {
	in := &dynamodb.UpdateItemInput{TableName: &d.users, Key: key(pk), UpdateExpression: &expr,
		ConditionExpression: aws.String(cond)}
	if len(vals) > 0 {
		in.ExpressionAttributeValues = vals
	}
	_, err := d.ddb.UpdateItem(ctx, in)
	return err
}

// updateReady applies expr only while ws_status is ready, so a suspend racing with an orchestrator switch or update
// does not write the old orchestrator's idle_wake_at onto an updating workspace.
func (d *ddbIdleStore) updateReady(ctx context.Context, pk, expr string, vals map[string]types.AttributeValue) error {
	vals[":ready"] = s(statusReady)
	err := d.updateCond(ctx, pk, expr, "attribute_exists(email) AND ws_status = :ready", vals)
	var cf *types.ConditionalCheckFailedException
	if errors.As(err, &cf) {
		return nil
	}
	return err
}

func (d *ddbIdleStore) MarkAwake(ctx context.Context, pk string, since time.Time) error {
	return d.update(ctx, pk, "SET idle_awake_since = :t REMOVE idle_wake_at", map[string]types.AttributeValue{":t": n(since.Unix())})
}

func (d *ddbIdleStore) MarkAsleep(ctx context.Context, pk string) error {
	return d.update(ctx, pk, "REMOVE idle_awake_since", nil)
}

func (d *ddbIdleStore) MarkSuspended(ctx context.Context, pk string, at, wake time.Time) error {
	vals := map[string]types.AttributeValue{":at": n(at.Unix())}
	if wake.IsZero() {
		return d.updateReady(ctx, pk, "SET idle_suspended = :at REMOVE idle_awake_since, idle_wake_at", vals)
	}
	vals[":w"] = n(wake.Unix())
	return d.updateReady(ctx, pk, "SET idle_suspended = :at, idle_wake_at = :w REMOVE idle_awake_since", vals)
}

func (d *ddbIdleStore) ClearWake(ctx context.Context, pk string) error {
	return d.update(ctx, pk, "REMOVE idle_wake_at", nil)
}

func (d *ddbIdleStore) MarkEvicted(ctx context.Context, pk string, at, wake time.Time) error {
	vals := map[string]types.AttributeValue{":at": n(at.Unix())}
	if wake.IsZero() {
		return d.updateReady(ctx, pk, "SET evict_suspended = :at REMOVE idle_awake_since, idle_wake_at", vals)
	}
	vals[":w"] = n(wake.Unix())
	return d.updateReady(ctx, pk, "SET evict_suspended = :at, idle_wake_at = :w REMOVE idle_awake_since", vals)
}

func (d *ddbIdleStore) SeedSSOSeen(ctx context.Context, pk string, at time.Time) error {
	return d.update(ctx, pk, "SET sso_seen = if_not_exists(sso_seen, :t)", map[string]types.AttributeValue{":t": n(at.Unix())})
}
