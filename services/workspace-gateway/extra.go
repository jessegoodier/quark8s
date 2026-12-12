package main

// Extra workspaces: an admin may run any number of workspaces beside their main one, e.g. one per persona to test that
// persona's environment. Each is actor <name> in the owner's atespace u-<id>, so everything keyed by the atespace is
// shared with the main workspace: Bedrock spend (one daily quota per user), the GitHub token and the Bob key. The owner's
// idle timeout and SSO freshness apply to every one of them (idle.go), and their SSH keys and git identity are pushed to
// each. Records: WS#<id>#<name> and NAME#<name> (registry.go). They count toward WORKSPACE_CAP.
//
// Way in: the browser, by
// switching: openExtra sets extraCookie and pairs the browser with it, and from then on the gateway proxies the whole
// host to that workspace (ServeHTTP) until the user switches back. Quark can't run under a sub path, so it's one workspace
// per browser at a time. They are created under New workspace on the advanced page, and listed, opened (through the
// switch page) and deleted in Your workspaces on /quark8s/settings (workspaces.go).

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"regexp"
	"slices"
	"strings"
	"time"
)

// workspaceName is an extra workspace's name: one DNS label, as it is the actor name and becomes its hostnames.
var workspaceName = regexp.MustCompile(`^[a-z][a-z0-9-]{0,28}[a-z0-9]$`)

// reservedNames are labels quark8s's own hosts use or may use; an extra workspace can't take them.
var reservedNames = map[string]bool{
	actorName: true, // the main workspace's actor
	"ws":      true, "vpn": true, "www": true, "api": true, "admin": true, "auth": true, "oauth2": true, "login": true,
	"sso": true, "quark8s": true, "github": true, "status": true,
	"t4": true, "t4-stage": true, "t4-prod": true, "mail": true,
}

// validWorkspaceName reports whether name may name an extra workspace. "--" is out: it marks punycode (xn--) labels.
func validWorkspaceName(name string) bool {
	return workspaceName.MatchString(name) && !reservedNames[name] && !strings.Contains(name, "--")
}

// extras reads owner's extra workspaces, in name order; one that can't be read is left out (and logged).
func (g *gateway) extras(ctx context.Context, owner *workspace) []*workspace {
	var out []*workspace
	for _, name := range owner.Extras {
		x, err := g.reg.Extra(ctx, owner, name)
		if err != nil {
			slog.Warn("extra workspace", "user", owner.User, "name", name, "err", err)
		}
		if x != nil {
			out = append(out, x)
		}
	}
	return out
}

func (g *gateway) createExtra(w http.ResponseWriter, r *http.Request, email string) {
	ctx := r.Context()
	owner, err := g.reg.Lookup(ctx, email)
	if err != nil || owner == nil {
		g.render(w, email, owner, lookupMsg(err, "Create your main workspace first."))
		return
	}
	name, persona := strings.ToLower(strings.TrimSpace(r.PostFormValue("name"))), r.PostFormValue("persona")
	switch {
	case !validWorkspaceName(name):
		g.render(w, email, owner, "Name it with 2 to 30 lowercase letters, digits and dashes, starting with a letter (not "+
			"a reserved name like ws or vpn).")
		return
	case !g.personas.has(persona):
		g.render(w, email, owner, "Unknown persona.")
		return
	}
	cfg, ok := g.creationConfig(r)
	if !ok {
		g.render(w, email, owner, "Choose Quark, T3 Code or Paperclip.")
		return
	}
	x, err := g.reg.ClaimExtra(ctx, owner, name, persona, cfg)
	switch {
	case errors.Is(err, errNameTaken):
		g.render(w, email, owner, "The name "+name+" is taken. Names are shared by everyone: they become hostnames.")
		return
	case errors.Is(err, errFull):
		g.render(w, email, owner, "This cluster is full: no more workspaces can be created right now.")
		return
	case err != nil:
		g.render(w, email, owner, errText(err, "Creating the workspace failed. Try again."))
		return
	}
	slog.Info("provisioning extra", "email", email, "user", owner.User, "name", name, "persona", persona)
	go g.provisionExtra(owner, x)                                       //nolint:gosec // async provisioning intentionally outlives the HTTP redirect
	http.Redirect(w, r, settingsPath+"#workspace", http.StatusSeeOther) // its row in Your workspaces
}

// provisionExtra runs detached from the request, like provision; the advanced page shows its status.
func (g *gateway) provisionExtra(owner, x *workspace) {
	ctx, cancel := context.WithTimeout(context.Background(), provisionTimeout)
	defer cancel()
	e := requestLog{User: x.User, Email: owner.Email, Action: "create-extra", Result: statusReady, Ref: x.Ref, Detail: x.Persona}
	opts := ownerEgress(owner)
	opts.workspaceConfig = x.workspaceConfig
	err := g.prov.Provision(ctx, x.Ref, x.Persona, opts)
	if err != nil {
		slog.Error("provision extra", "user", x.User, "name", x.Name, "err", err)
		e.Result, e.Detail = statusFailed, err.Error()
	}
	if err == nil { // best effort, as for the main workspace
		name, mail, _ := gitIdentity(owner, owner.Email)
		if err := g.prov.GitIdentity(ctx, x.Ref, name, mail); err != nil {
			slog.Warn("extra git identity", "user", x.User, "name", x.Name, "err", err)
		}
		if who := githubLogin(owner); who != "" {
			_ = g.prov.HostLabel(ctx, x.Ref, who+"@"+x.Name, who)
		}
	}
	e.WorkerPod, e.Node = g.prov.Assignment(ctx, x.Ref)
	detail := "" // the record's detail is shown to the user: the error, not the request log's persona
	if e.Result == statusFailed {
		detail = e.Detail
	}
	if err := g.reg.SetExtraStatus(ctx, x.User, x.Name, e.Result, detail); err != nil {
		slog.Error("set extra status", "user", x.User, "name", x.Name, "err", err)
	}
	g.log(e)
	if e.Result == statusReady && g.sshKeys != nil { // now that it is ready, the owner's next sync includes it
		if fresh, err := g.reg.LookupUser(ctx, owner.User); err == nil && fresh != nil {
			fresh.Email = owner.Email
			g.resyncSSHKeys(ctx, fresh)
		}
	}
}

func (g *gateway) deleteExtra(w http.ResponseWriter, r *http.Request, email string) {
	ctx := r.Context()
	owner, err := g.reg.Lookup(ctx, email)
	if err != nil || owner == nil {
		g.render(w, email, owner, lookupMsg(err, "You don't have a workspace yet."))
		return
	}
	name := r.PostFormValue("name")
	x, err := g.reg.Extra(ctx, owner, name) // only the owner's own: the key is WS#<their id>#<name>
	if err != nil || x == nil {
		g.render(w, email, owner, lookupMsg(err, "No such workspace."))
		return
	}
	if x.Status == statusCreating && time.Since(x.Updated) < staleCreate {
		g.render(w, email, owner, "It is still being created. Delete it once that finishes.")
		return
	}
	e := requestLog{User: x.User, Email: email, Action: "delete-extra", Result: "ok", Ref: x.Ref, Detail: x.Persona}
	if err := g.prov.Delete(ctx, x.Ref); err != nil {
		slog.Error("delete extra actor", "user", x.User, "name", name, "err", err)
		e.Result, e.Detail = "failed", err.Error()
		g.log(e)
		g.render(w, email, owner, "Deleting the workspace failed: "+err.Error())
		return
	}
	if err := g.reg.DeleteExtra(ctx, x.User, name); err != nil {
		slog.Error("delete extra record", "user", x.User, "name", name, "err", err)
		e.Result, e.Detail = "failed", err.Error()
		g.log(e)
		g.render(w, email, owner, "The workspace is gone, but its record could not be updated. Try deleting it again.")
		return
	}
	g.log(e)
	owner.Extras = slices.DeleteFunc(owner.Extras, func(n string) bool { return n == name })
	g.renderNotice(w, email, owner, "", fmt.Sprintf("Deleted %s. Its files are gone; the name is free again.", name))
}

// lookupMsg is the error to show after a registry read: a failure, else notFound (nothing there).
func lookupMsg(err error, notFound string) string {
	if err != nil {
		return errText(err, "Looking up your workspace failed. Try again.")
	}
	return notFound
}

// resyncSSHKeys pushes owner's saved SSH keys to their running workspaces (main and extra), as Sync now does.
func (g *gateway) resyncSSHKeys(ctx context.Context, owner *workspace) {
	cfg, err := g.sshKeys.LoadSSHKeys(ctx, owner.User)
	if err != nil || (len(cfg.ManualKeys) == 0 && !cfg.GitHubPull && owner.SSHKeysUpdated.IsZero()) {
		return // never saved any; an emptied list is still pushed, which revokes the old keys
	}
	manual, err := ValidateAuthorizedKeys(strings.Join(cfg.ManualKeys, "\n"))
	if err != nil {
		slog.Warn("parse ssh keys for extras", "user", owner.User, "err", err)
		return
	}
	_, _, _, _ = g.syncSSHKeysToWorkspace(ctx, owner, manual, cfg.GitHubPull, true)
}

// pushSSHKeysOnWake brings a workspace that was asleep during a key change up to date (idleController.onAwake).
func (g *gateway) pushSSHKeysOnWake(ctx context.Context, user string) {
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	owner, err := g.reg.LookupUser(ctx, user)
	if err != nil || owner == nil || owner.Status != statusReady {
		return
	}
	g.resyncSSHKeys(ctx, owner)
}

// pushKeysToExtras gives owner's ready extra workspaces the same authorized_keys as the main one: only running ones
// when onlyIfRunning (a push would otherwise resume them).
// A suspended extra misses the push and catches up when it wakes (pushSSHKeysOnWake).
func (g *gateway) pushKeysToExtras(ctx context.Context, owner *workspace, lines []string, onlyIfRunning bool) {
	for _, x := range g.extras(ctx, owner) {
		if x.Status != statusReady {
			continue
		}
		if onlyIfRunning && g.actorRunning != nil {
			if running, err := g.actorRunning(ctx, x.Ref); err != nil || !running {
				continue
			}
		}
		if err := g.prov.AuthorizedKeys(ctx, x.Ref, lines); err != nil {
			slog.Warn("push authorized_keys to extra", "user", owner.User, "name", x.Name, "err", err)
		}
	}
}

// extraCookie names the extra workspace this browser is switched to. It only picks among the signed-in user's own
// workspaces (readyExtra looks it up under their id), so a forged value reaches nothing new.
const extraCookie = "t4_ws"

// currentExtra is the extra workspace this browser is switched to, "" for the main one.
func currentExtra(r *http.Request) string {
	c, err := r.Cookie(extraCookie)
	if err != nil || !validWorkspaceName(c.Value) {
		return ""
	}
	return c.Value
}

func clearExtraCookie(w http.ResponseWriter) {
	http.SetCookie(w, &http.Cookie{Name: extraCookie, Path: "/", MaxAge: -1, Secure: true, HttpOnly: true, SameSite: http.SameSiteLaxMode})
}

// readyExtra is owner's extra workspace name once it is ready (cached like the main one) or updating; nil when it isn't,
// or when the request may not use extra workspaces (mayUseExtraWorkspaces: losing the group closes them too).
func (g *gateway) readyExtra(ctx context.Context, owner *workspace, name string, r *http.Request) (*workspace, error) {
	if !g.mayUseExtraWorkspaces(r) {
		return nil, nil
	}
	return g.cachedReady(extraKey(owner.User, name), func() (*workspace, error) { return g.reg.Extra(ctx, owner, name) })
}

// openExtra switches this browser to the user's extra workspace name and pairs it there; name "" goes back to the main
// workspace (pairBrowser). The cookie is what makes the gateway proxy this browser to that workspace.
func (g *gateway) openExtra(w http.ResponseWriter, r *http.Request, email string) {
	name := r.PostFormValue("name")
	if name == "" {
		g.pairBrowser(w, r, email)
		return
	}
	ctx := r.Context()
	owner, err := g.reg.Lookup(ctx, email)
	if err != nil || owner == nil {
		g.render(w, email, owner, lookupMsg(err, "You don't have a workspace yet."))
		return
	}
	x, err := g.reg.Extra(ctx, owner, name)
	if err != nil || x == nil || x.Status != statusReady {
		g.render(w, email, owner, lookupMsg(err, "That workspace is not ready."))
		return
	}
	if g.wakeFirst(w, r, x.Ref, name) {
		return
	}
	dest, err := g.openDestination(ctx, x)
	if err != nil {
		slog.Warn("t3 pair extra", "user", x.User, "name", name, "err", err)
		g.render(w, email, owner, "Could not sign your browser into T3. Try again.")
		return
	}
	g.logOpen(ctx, x, email, "pair-extra", name)
	http.SetCookie(w, &http.Cookie{Name: extraCookie, Value: name, Path: "/", Secure: true, HttpOnly: true, SameSite: http.SameSiteLaxMode})
	w.Header().Set("Cache-Control", "no-store")
	http.Redirect(w, r, dest, http.StatusSeeOther) //nolint:gosec // dest is "/" or "/pair#token=..." from openDestination, never user input
}
