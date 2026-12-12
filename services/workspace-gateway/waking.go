package main

// While a workspace is suspended, the router holds each request until the actor has resumed. A cold boot from S3
// takes about 40 s, and the browser, oauth2-proxy or the router gives up long before that with a bare 504 or a
// Quark "can't connect". So before proxying, the gateway checks the actor's state itself, starts the resume and answers
// at once: a browser page load gets a status page that reloads until the workspace is up, anything else (Quark's
// fetches and WebSocket reconnects) a quick 503 with Retry-After. Errors on the way show the same way.

import (
	"context"
	"errors"
	"fmt"
	"html"
	"log/slog"
	"net/http"
	"strings"
	"time"

	ateapi "go.ate.dev/substrate/api/ateapi/v1"
)

// actorWaker is the part of the ATE API the gateway needs to wake a workspace (ateProvisioner).
type actorWaker interface {
	ActorState(ctx context.Context, ref actorRef) (ateapi.ActorState, error)
	Resume(ctx context.Context, ref actorRef) error
}

const (
	runningTTL  = 15 * time.Second // a RUNNING answer skips the state check for this long
	stateWait   = 5 * time.Second  // a slow ATE API falls back to the old path (the router resumes on its own)
	wakeTimeout = 3 * time.Minute  // one resume attempt; the page's next reload starts another
	wakeBackoff = 5 * time.Second  // after a failed attempt (e.g. the pool is full), before the next one
	wakeRetry   = "3"              // seconds, in Retry-After and the page's refresh
)

// wake is one resume attempt: when it started, and how it ended (zero end: still running).
type wake struct {
	started, ended time.Time
	err            error
}

// bareUpstream: the router or Quark answered 502/503/504 with no body, which a browser shows as a blank error page.
type bareUpstream struct{ code int }

func (e *bareUpstream) Error() string {
	return fmt.Sprintf("workspace answered %d with no body", e.code)
}

// awake reports whether ref can be proxied now. When it can't, it has started a resume (one per actor at a time)
// and returns the attempt in progress, or the last one that failed. A failed state check proxies as before.
func (g *gateway) awake(ctx context.Context, ref actorRef) (bool, wake) {
	if g.waker == nil {
		return true, wake{}
	}
	now := time.Now()
	g.mu.Lock()
	until, ok := g.running[ref]
	g.mu.Unlock()
	if ok && now.Before(until) {
		return true, wake{}
	}
	sctx, cancel := context.WithTimeout(ctx, stateWait)
	state, err := g.waker.ActorState(sctx, ref)
	cancel()
	if err != nil {
		slog.Warn("actor state; proxying", "actor", ref.atespace+"/"+ref.name, "err", err)
		return true, wake{}
	}
	g.mu.Lock()
	defer g.mu.Unlock()
	switch state {
	case ateapi.ActorState_ACTOR_STATE_RUNNING:
		g.running[ref] = now.Add(runningTTL)
		delete(g.wakes, ref)
		return true, wake{}
	case ateapi.ActorState_ACTOR_STATE_CRASHED:
		return true, wake{} // the dialer reverts it to its last snapshot, then the router resumes it
	case ateapi.ActorState_ACTOR_STATE_SUSPENDED:
		// None yet, or the last one failed a while ago: start one. Its error stays on the page until it ends.
		if w, ok := g.wakes[ref]; !ok || (!w.ended.IsZero() && now.Sub(w.ended) >= wakeBackoff) {
			g.wakes[ref] = wake{started: now, err: w.err}
			go g.resume(ref) //nolint:gosec // async workspace wake intentionally outlives the polling HTTP request
		}
	}
	// SUSPENDED, or in between (RESUMING, SUSPENDING): wait for it.
	w, ok := g.wakes[ref]
	if !ok {
		w = wake{started: now}
	}
	return false, w
}

func (g *gateway) resume(ref actorRef) {
	ctx, cancel := context.WithTimeout(context.Background(), wakeTimeout)
	defer cancel()
	start := time.Now()
	err := g.waker.Resume(ctx, ref)
	g.mu.Lock()
	defer g.mu.Unlock()
	if err != nil {
		slog.Warn("wake", "actor", ref.atespace+"/"+ref.name, "err", err, "took", time.Since(start).Round(time.Millisecond))
		g.wakes[ref] = wake{started: start, ended: time.Now(), err: err}
		return
	}
	slog.Info("wake", "actor", ref.atespace+"/"+ref.name, "took", time.Since(start).Round(time.Millisecond))
	delete(g.wakes, ref)
	g.running[ref] = time.Now().Add(runningTTL)
}

// forgetRunning makes the next request re-check ref's state, after the proxy failed to reach it.
func (g *gateway) forgetRunning(ref actorRef) {
	g.mu.Lock()
	delete(g.running, ref)
	g.mu.Unlock()
}

// wantsPage: a browser page load, which can show HTML. Quark's fetches, its WebSocket and other clients get status codes.
func wantsPage(r *http.Request) bool {
	if r.Method != http.MethodGet && r.Method != http.MethodHead {
		return false
	}
	if mode := r.Header.Get("Sec-Fetch-Mode"); mode != "" {
		return mode == "navigate"
	}
	return strings.Contains(r.Header.Get("Accept"), "text/html")
}

// notReady answers a request for a workspace that isn't running yet.
func notReady(w http.ResponseWriter, r *http.Request, wk wake) {
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("Retry-After", wakeRetry)
	if !wantsPage(r) {
		http.Error(w, "workspace is starting; retry shortly", http.StatusServiceUnavailable)
		return
	}
	status := `<span class="pill creating">Starting</span>`
	note := `Restoring it from its last snapshot usually takes under a minute. Your files and agent sessions are kept.`
	if wk.err != nil {
		status = `<span class="pill failed">Retrying</span>`
		note = "The last attempt to start it failed (" + html.EscapeString(shortErr(wk.err)) +
			"). Trying again. If this keeps happening, ask an admin; the workers may be full."
	}
	statusPage(w, "Waking your workspace", "Waking up your workspace", fmt.Sprintf(
		`<p class="row">%s <span class="muted">started %s ago</span></p><p class="muted" role="status">%s This page reloads by itself and opens your workspace when it is up.</p>`,
		status, time.Since(wk.started).Round(time.Second), note))
}

// unreachable answers a request the proxy couldn't complete: the tunnel failed, timed out, or came back as a bare 5xx.
func unreachable(w http.ResponseWriter, r *http.Request, err error) {
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("Retry-After", wakeRetry)
	code := http.StatusBadGateway
	var bare *bareUpstream
	switch {
	case errors.As(err, &bare):
		code = bare.code
	case errors.Is(err, context.DeadlineExceeded):
		code = http.StatusGatewayTimeout
	}
	if !wantsPage(r) {
		http.Error(w, "workspace is not reachable right now; retry shortly", code)
		return
	}
	statusPage(w, "Workspace not reachable", "Your workspace is not answering", fmt.Sprintf(
		`<p class="row"><span class="pill failed">%d</span> <span class="muted">%s</span></p><p class="muted" role="status">It may still be starting or moving to another worker. This page tries again by itself. If it keeps failing, check the workspace on <a href="%s">settings</a>.</p>`,
		code, html.EscapeString(shortErr(err)), settingsPath))
}

// statusPage is a 503 in the settings theme that reloads itself every wakeRetry seconds, like updatingPage.
func statusPage(w http.ResponseWriter, title, heading, bodyHTML string) {
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	w.WriteHeader(http.StatusServiceUnavailable)
	fmt.Fprintf(w, `%s<title>%s · quark8s</title><meta http-equiv="refresh" content="%s">%s
<div style="max-width:640px;margin:0 auto"><h1>%s</h1><div class="box">%s</div></div>%s`,
		pageHead, html.EscapeString(title), wakeRetry, pageBar, html.EscapeString(heading), bodyHTML, pageEnd)
}

// shortErr keeps the page readable: the last part of a wrapped gRPC/dial error, at most 160 characters.
func shortErr(err error) string {
	s := err.Error()
	if i := strings.LastIndex(s, "desc = "); i >= 0 {
		s = s[i+len("desc = "):]
	}
	if len(s) > 160 {
		s = s[:160] + "…"
	}
	return s
}
