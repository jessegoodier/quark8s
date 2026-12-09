package main

// Who may SSH to which workspace (AGENTS.md: Security policies in code: optimize for readability). Everything up to the
// store is pure. The settings page shows the decision; ssh_gateway.go enforces it.
//
//   Deployment: SSH_ACCESS is how the SSH gateway is reached: public, vpn, tailscale, or disabled.
//   Group:      admins turn SSH off for an SSO group (META#ssh groups_off). Not listed: on.
//   User:       admins set one person on or off (USER#<id> ssh_access), which beats their groups. Not set: groups decide.

import (
	"context"
	"fmt"
	"log/slog"
	"net/http"
	"regexp"
	"slices"
	"strings"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb/types"
)

type sshMode string

const (
	sshDisabled  sshMode = "disabled"
	sshPublic    sshMode = "public"    // internet-facing load balancer
	sshVPN       sshMode = "vpn"       // internal load balancer, VPN addresses only
	sshTailscale sshMode = "tailscale" // a Tailscale node
)

// parseSSHMode reads SSH_ACCESS. Unset is disabled; a typo is an error, never an open door.
func parseSSHMode(v string) (sshMode, error) {
	switch m := sshMode(v); m {
	case "", sshDisabled:
		return sshDisabled, nil
	case sshPublic, sshVPN, sshTailscale:
		return m, nil
	}
	return sshDisabled, fmt.Errorf("SSH_ACCESS %q is not disabled, public, vpn or tailscale", v)
}

// A user's ssh_access.
const (
	sshUserInherit = ""
	sshUserOn      = "on"
	sshUserOff     = "off"
)

// sshAllowed decides whether a person may use SSH at all. "" allows; anything else is why not, for the user to read.
func sshAllowed(mode sshMode, admin bool, user string, groups []string, groupsOff map[string]bool) (denied string) {
	switch mode {
	case sshPublic, sshVPN, sshTailscale:
	default:
		return "SSH is turned off on this quark8s."
	}
	if !admin {
		return "SSH is for admins only."
	}
	switch user {
	case sshUserOn:
		return "" // an admin's explicit yes beats the groups
	case sshUserOff:
		return "An admin turned SSH off for you."
	case sshUserInherit:
	default:
		return "Your SSH setting is not valid. Ask an admin." // fail closed
	}
	for _, g := range groups {
		if groupsOff[g] { // one group that is off is enough: being in another group must not undo it
			return "SSH is turned off for your group " + g + "."
		}
	}
	return ""
}

// sshKeyAllowed: the offered key is one the user saved, or one from their GitHub account while that is switched on.
func sshKeyAllowed(ws *workspace, fingerprint string) bool {
	if slices.Contains(ws.SSHManualFPs, fingerprint) {
		return true
	}
	return ws.SSHGitHubPull && slices.Contains(ws.SSHGitHubFPs, fingerprint)
}

// sshFresh: SSH must not outlive the SSO session. Without this, a connection would resume a workspace the idle
// controller put to sleep because its owner stopped signing in. Never signed in is not fresh.
func sshFresh(ssoSeen, now time.Time, staleAfter time.Duration) bool {
	if staleAfter <= 0 { // SSO_STALE_AFTER=0: the freshness rule is off everywhere
		return true
	}
	return !ssoSeen.IsZero() && !isSSOStale(ssoSeen, now, staleAfter)
}

// sshHostSuffix makes `Host *.quark8s` in ~/.ssh/config match. It is never looked up in DNS.
const sshHostSuffix = ".quark8s"

// sshTarget is the workspace name for the host and port a client asks to be forwarded to: "" for the main one. Only
// the SSH port may be asked for, so the gateway can't be used to reach Quark or the pairing endpoint.
func sshTarget(host string, port uint32) (name string, ok bool) {
	if port != 22 && port != workspaceSSHPort { // 22: what ssh asks for by default
		return "", false
	}
	name = strings.TrimSuffix(strings.ToLower(host), sshHostSuffix)
	if name == actorName {
		return "", true
	}
	return name, validWorkspaceName(name)
}

// --- Where the switches are stored, and the admin form that sets them ---

const sshPolicyKey = "META#ssh"

type sshPolicyStore interface {
	SSHGroupsOff(ctx context.Context) (map[string]bool, error)
	SetSSHGroup(ctx context.Context, group string, on bool) error
	// SetSSHUser saves sshUserOn, sshUserOff or sshUserInherit for a user who has a workspace.
	SetSSHUser(ctx context.Context, user, setting string) error
}

func stringSet(item map[string]types.AttributeValue, k string) map[string]bool {
	out := map[string]bool{}
	if v, ok := item[k].(*types.AttributeValueMemberSS); ok {
		for _, e := range v.Value {
			out[e] = true
		}
	}
	return out
}

func (d *ddbRegistry) SSHGroupsOff(ctx context.Context) (map[string]bool, error) {
	out, err := d.ddb.GetItem(ctx, &dynamodb.GetItemInput{TableName: &d.users, Key: key(sshPolicyKey), ConsistentRead: aws.Bool(true)})
	if err != nil {
		return nil, err
	}
	return stringSet(out.Item, "groups_off"), nil
}

func (d *ddbRegistry) SetSSHGroup(ctx context.Context, group string, on bool) error {
	expr := "ADD groups_off :g"
	if on {
		expr = "DELETE groups_off :g"
	}
	_, err := d.ddb.UpdateItem(ctx, &dynamodb.UpdateItemInput{TableName: &d.users, Key: key(sshPolicyKey), UpdateExpression: &expr,
		ExpressionAttributeValues: map[string]types.AttributeValue{":g": &types.AttributeValueMemberSS{Value: []string{group}}}})
	return err
}

func (d *ddbRegistry) SetSSHUser(ctx context.Context, user, setting string) error {
	in := &dynamodb.UpdateItemInput{TableName: &d.users, Key: key("USER#" + user),
		UpdateExpression: aws.String("REMOVE ssh_access"), ConditionExpression: aws.String("attribute_exists(email)")}
	if setting != sshUserInherit {
		in.UpdateExpression = aws.String("SET ssh_access = :v")
		in.ExpressionAttributeValues = map[string]types.AttributeValue{":v": s(setting)}
	}
	_, err := d.ddb.UpdateItem(ctx, in)
	return err
}

// sshDenied is why email (ws: their workspace, nil before they have one) may not use SSH; "" when they may. An
// unreadable policy denies.
func (g *gateway) sshDenied(ctx context.Context, ws *workspace, groups string) string {
	if g.sshMode == "" || g.sshMode == sshDisabled || g.sshPolicy == nil {
		return sshAllowed(sshDisabled, false, sshUserInherit, nil, nil)
	}
	off, err := g.sshPolicy.SSHGroupsOff(ctx)
	if err != nil {
		slog.Error("ssh policy", "err", err)
		return "Your SSH access could not be checked. Try again in a minute."
	}
	setting := sshUserInherit
	if ws != nil {
		setting = ws.SSHAccess
	}
	return sshAllowed(g.sshMode, g.admins.member([]string{groups}), setting, strings.Split(groups, ","), off)
}

const sshAccessPath = groupsPath + "/ssh" // POST, from the Groups page

// sshGroupName is a group SSH can be switched for: only quark8s_* groups are recorded (storedGroups), so a switch on
// any other would silently do nothing.
var sshGroupName = regexp.MustCompile(`^quark8s_[A-Za-z0-9_.-]{1,100}$`)

// saveSSHAccess is the Groups page's SSH switches: group=<name> or user=<id>, and access=on|off (or "", a user only).
// serveAdmin has checked that the caller is an admin.
func (g *gateway) saveSSHAccess(w http.ResponseWriter, r *http.Request, email string) {
	if r.Method != http.MethodPost || !sameOrigin(r) {
		page(w, http.StatusForbidden, "Cross-origin request refused.")
		return
	}
	group, user, access := r.PostFormValue("group"), r.PostFormValue("user"), r.PostFormValue("access")
	e := requestLog{Email: email, Action: "ssh-access", Result: "ok"}
	var err error
	switch {
	case sshGroupName.MatchString(group) && user == "" && (access == sshUserOn || access == sshUserOff):
		e.Detail = "group " + group + ": " + access
		err = g.sshPolicy.SetSSHGroup(r.Context(), group, access == sshUserOn)
	case group == "" && dnsLabel.MatchString(user) && (access == sshUserOn || access == sshUserOff || access == sshUserInherit):
		e.User, e.Detail = user, "user "+user+": "+access
		err = g.sshPolicy.SetSSHUser(r.Context(), user, access)
	default:
		page(w, http.StatusBadRequest, "Not a valid SSH setting.")
		return
	}
	if err != nil {
		slog.Error("ssh access", "detail", e.Detail, "err", err)
		page(w, http.StatusServiceUnavailable, "Saving failed. Try again.")
		return
	}
	slog.Info("ssh access changed", "by", email, "detail", e.Detail)
	g.log(e)
	g.admin.forget()
	http.Redirect(w, r, groupsPath, http.StatusSeeOther)
}
