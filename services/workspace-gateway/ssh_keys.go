package main

// SSH authorized_keys management (AGENTS.md: Security policies in code: optimize
// for readability).
//
// Users can combine:
//   1. An opt-in GitHub auto-pull (GET /users/<github_login>/keys, strictly using the user's proven GitHub App login).
//   2. A manual OpenSSH public-key textbox (stored KMS-encrypted in DynamoDB as ssh_keys_ct on USER#<id>, or PRE#<email>
//      before the workspace is created).
//
// Every key line from both sources passes ValidateAuthorizedKeys before storage or injection into the workspace.
// Inside the workspace, POST /authorized-keys on workspace-pairing atomically overwrites ~/.ssh/authorized_keys as the
// single source of truth so removing a key in /quark8s/settings or GitHub reliably revokes access on the next sync.

import (
	"context"
	"crypto/rsa"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/url"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb/types"
	"github.com/aws/aws-sdk-go-v2/service/kms"
	"golang.org/x/crypto/ssh"
)

const (
	sshKeyPurpose     = "ssh-authorized-keys"
	minRSABits        = 2048
	maxAuthorizedKeys = 50
	maxSSHCommentLen  = 200
	sshSyncInterval   = time.Hour
)

// allowedSSHKeyTypes is the explicit allowlist of accepted OpenSSH public key algorithms.
// Legacy weak algorithms (ssh-dss / DSA, sk-less deprecated types) are denied by omission.
var allowedSSHKeyTypes = map[string]bool{
	ssh.KeyAlgoED25519:    true, // ssh-ed25519
	ssh.KeyAlgoECDSA256:   true, // ecdsa-sha2-nistp256
	ssh.KeyAlgoECDSA384:   true, // ecdsa-sha2-nistp384
	ssh.KeyAlgoECDSA521:   true, // ecdsa-sha2-nistp521
	ssh.KeyAlgoSKED25519:  true, // sk-ssh-ed25519@openssh.com (hardware security keys)
	ssh.KeyAlgoSKECDSA256: true, // sk-ecdsa-sha2-nistp256@openssh.com
	ssh.KeyAlgoRSA:        true, // ssh-rsa (additionally requires >= 2048-bit modulus)
}

// ValidatedSSHKey is a normalized, strictly validated OpenSSH public key line.
type ValidatedSSHKey struct {
	Line        string // "<type> <base64>[ <comment>]"
	Fingerprint string // "SHA256:..."
	Type        string
	Comment     string
}

// ValidateAuthorizedKeys parses and validates a newline-separated block of OpenSSH public keys.
//
// Security policy (fail-closed):
//   - Blank lines and "# ..." comment lines are skipped.
//   - Any line mentioning "PRIVATE KEY" is rejected immediately so users never accidentally store a private key.
//   - Any authorized_keys prefix option (e.g., command="...", environment="...", from="...") is rejected.
//   - Only key types in allowedSSHKeyTypes are accepted; ssh-rsa keys must be at least 2048 bits.
//   - Duplicate keys (same SHA-256 fingerprint) are deduplicated; total unique keys are capped at maxAuthorizedKeys.
func ValidateAuthorizedKeys(raw string) ([]ValidatedSSHKey, error) {
	var out []ValidatedSSHKey
	seen := map[string]bool{}
	lines := strings.Split(strings.ReplaceAll(raw, "\r\n", "\n"), "\n")
	for i, line := range lines {
		line = strings.TrimSpace(line)
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		if strings.Contains(strings.ToUpper(line), "PRIVATE KEY") {
			return nil, fmt.Errorf("line %d: private keys are never accepted; paste only your public key (.pub)", i+1)
		}
		k, err := validateSingleSSHKey(line)
		if err != nil {
			return nil, fmt.Errorf("line %d: %w", i+1, err)
		}
		if seen[k.Fingerprint] {
			continue
		}
		seen[k.Fingerprint] = true
		out = append(out, k)
		if len(out) > maxAuthorizedKeys {
			return nil, fmt.Errorf("too many SSH keys (maximum %d)", maxAuthorizedKeys)
		}
	}
	return out, nil
}

func validateSingleSSHKey(line string) (ValidatedSSHKey, error) {
	if hasControlChar(line) {
		return ValidatedSSHKey{}, errors.New("key contains control characters")
	}
	pub, comment, options, rest, err := ssh.ParseAuthorizedKey([]byte(line))
	if err != nil {
		return ValidatedSSHKey{}, errors.New("not a valid OpenSSH public key")
	}
	if len(strings.TrimSpace(string(rest))) > 0 {
		return ValidatedSSHKey{}, errors.New("unexpected trailing data after key")
	}
	if len(options) > 0 {
		return ValidatedSSHKey{}, errors.New("authorized_keys options (such as command= or from=) are not allowed")
	}
	keyType := pub.Type()
	if !allowedSSHKeyTypes[keyType] {
		return ValidatedSSHKey{}, fmt.Errorf("unsupported SSH key type %q", keyType)
	}
	if keyType == ssh.KeyAlgoRSA {
		cpk, ok := pub.(ssh.CryptoPublicKey)
		if !ok {
			return ValidatedSSHKey{}, errors.New("unable to inspect RSA key strength")
		}
		rsaPub, ok := cpk.CryptoPublicKey().(*rsa.PublicKey)
		if !ok || rsaPub.N.BitLen() < minRSABits {
			return ValidatedSSHKey{}, fmt.Errorf("RSA keys must be at least %d bits", minRSABits)
		}
	}
	comment = strings.TrimSpace(comment)
	if len(comment) > maxSSHCommentLen || hasControlChar(comment) {
		return ValidatedSSHKey{}, errors.New("invalid key comment")
	}
	canonical := strings.TrimSpace(string(ssh.MarshalAuthorizedKey(pub)))
	if comment != "" {
		canonical += " " + comment
	}
	return ValidatedSSHKey{
		Line:        canonical,
		Fingerprint: ssh.FingerprintSHA256(pub),
		Type:        keyType,
		Comment:     comment,
	}, nil
}

func hasControlChar(s string) bool {
	for _, r := range s {
		if r < 0x20 || r == 0x7f {
			return true
		}
	}
	return false
}

// MergeAuthorizedKeys combines manual and GitHub-pulled keys, preserving order and deduplicating by SHA-256 fingerprint.
func MergeAuthorizedKeys(groups ...[]ValidatedSSHKey) []ValidatedSSHKey {
	var merged []ValidatedSSHKey
	seen := map[string]bool{}
	for _, g := range groups {
		for _, k := range g {
			if seen[k.Fingerprint] {
				continue
			}
			seen[k.Fingerprint] = true
			merged = append(merged, k)
			if len(merged) == maxAuthorizedKeys {
				return merged
			}
		}
	}
	return merged
}

// --- Storage (KMS-encrypted ssh_keys_ct in users table) ---

type sshKeyConfig struct {
	ManualKeys []string  // plaintext OpenSSH public key lines (decrypted from ssh_keys_ct)
	ManualFPs  []string  // SHA-256 fingerprints of manual keys
	GitHubPull bool      // opt-in auto-pull from connected GitHub account
	GitHubFPs  []string  // SHA-256 fingerprints from last GitHub sync
	TotalCount int       // total keys last pushed to workspace
	Updated    time.Time // last user edit
	LastSync   time.Time // last successful push to workspace
	Pending    bool      // true when settings changed while workspace was suspended or push failed
}

type sshKeyStore interface {
	LoadSSHKeys(ctx context.Context, user string) (sshKeyConfig, error)
	SaveSSHKeys(ctx context.Context, user string, manual []ValidatedSSHKey, githubPull bool, pending bool) error
	MarkSSHSynced(ctx context.Context, user string, githubFPs []string, total int, at time.Time) error
	LoadPreSSHKeys(ctx context.Context, email string) (sshKeyConfig, error)
	SavePreSSHKeys(ctx context.Context, email string, manual []ValidatedSSHKey, githubPull bool) error
	ClearPreSSHKeys(ctx context.Context, email string) error
}

type sshDDBAPI interface {
	GetItem(context.Context, *dynamodb.GetItemInput, ...func(*dynamodb.Options)) (*dynamodb.GetItemOutput, error)
	UpdateItem(context.Context, *dynamodb.UpdateItemInput, ...func(*dynamodb.Options)) (*dynamodb.UpdateItemOutput, error)
}

type sshKMSAPI interface {
	Encrypt(context.Context, *kms.EncryptInput, ...func(*kms.Options)) (*kms.EncryptOutput, error)
	Decrypt(context.Context, *kms.DecryptInput, ...func(*kms.Options)) (*kms.DecryptOutput, error)
}

type awsSSHKeyStore struct {
	ddb          sshDDBAPI
	kms          sshKMSAPI
	table, keyID string
	now          func() time.Time
}

func (a *awsSSHKeyStore) seal(ctx context.Context, subject string, keys []string) ([]byte, error) {
	pt, err := json.Marshal(keys)
	if err != nil {
		return nil, err
	}
	out, err := a.kms.Encrypt(ctx, &kms.EncryptInput{
		KeyId:             &a.keyID,
		Plaintext:         pt,
		EncryptionContext: map[string]string{"purpose": sshKeyPurpose, "user": subject},
	})
	if err != nil {
		return nil, err
	}
	return out.CiphertextBlob, nil
}

func (a *awsSSHKeyStore) unseal(ctx context.Context, subject string, ct []byte) ([]string, error) {
	if len(ct) == 0 {
		return nil, nil
	}
	out, err := a.kms.Decrypt(ctx, &kms.DecryptInput{
		KeyId:             &a.keyID,
		CiphertextBlob:    ct,
		EncryptionContext: map[string]string{"purpose": sshKeyPurpose, "user": subject},
	})
	if err != nil {
		return nil, err
	}
	var keys []string
	if err := json.Unmarshal(out.Plaintext, &keys); err != nil {
		return nil, err
	}
	return keys, nil
}

func (a *awsSSHKeyStore) LoadSSHKeys(ctx context.Context, user string) (sshKeyConfig, error) {
	return a.load(ctx, "USER#"+user, user)
}

func (a *awsSSHKeyStore) LoadPreSSHKeys(ctx context.Context, email string) (sshKeyConfig, error) {
	return a.load(ctx, "PRE#"+email, "pre:"+email)
}

func (a *awsSSHKeyStore) load(ctx context.Context, pk, subject string) (sshKeyConfig, error) {
	out, err := a.ddb.GetItem(ctx, &dynamodb.GetItemInput{
		TableName:      &a.table,
		Key:            key(pk),
		ConsistentRead: aws.Bool(true),
	})
	if err != nil || out.Item == nil {
		return sshKeyConfig{}, err
	}
	it := out.Item
	cfg := sshKeyConfig{
		ManualFPs:  splitCSV(str(it, "ssh_manual_fps")),
		GitHubPull: boolAttr(it, "ssh_github_pull"),
		GitHubFPs:  splitCSV(str(it, "ssh_github_fps")),
		TotalCount: int(num(it, "ssh_keys_count")),
		Updated:    unix(it, "ssh_keys_updated"),
		LastSync:   unix(it, "ssh_keys_sync_at"),
		Pending:    boolAttr(it, "ssh_keys_pending"),
	}
	if b, ok := it["ssh_keys_ct"].(*types.AttributeValueMemberB); ok && len(b.Value) > 0 {
		keys, err := a.unseal(ctx, subject, b.Value)
		if err != nil {
			return sshKeyConfig{}, err
		}
		cfg.ManualKeys = keys
	}
	return cfg, nil
}

func (a *awsSSHKeyStore) SaveSSHKeys(ctx context.Context, user string, manual []ValidatedSSHKey, githubPull bool, pending bool) error {
	return a.save(ctx, "USER#"+user, user, manual, githubPull, pending, true)
}

func (a *awsSSHKeyStore) SavePreSSHKeys(ctx context.Context, email string, manual []ValidatedSSHKey, githubPull bool) error {
	return a.save(ctx, "PRE#"+email, "pre:"+email, manual, githubPull, true, false)
}

func (a *awsSSHKeyStore) save(ctx context.Context, pk, subject string, manual []ValidatedSSHKey, githubPull, pending, requireEmail bool) error {
	lines := make([]string, len(manual))
	fps := make([]string, len(manual))
	for i, k := range manual {
		lines[i] = k.Line
		fps[i] = k.Fingerprint
	}
	vals := map[string]types.AttributeValue{
		":gp":  &types.AttributeValueMemberBOOL{Value: githubPull},
		":fps": s(strings.Join(fps, ",")),
		":now": n(a.now().Unix()),
		":p":   &types.AttributeValueMemberBOOL{Value: pending},
	}
	expr := "SET ssh_github_pull = :gp, ssh_manual_fps = :fps, ssh_keys_updated = :now, ssh_keys_pending = :p"
	if len(lines) > 0 {
		ct, err := a.seal(ctx, subject, lines)
		if err != nil {
			return err
		}
		vals[":ct"] = &types.AttributeValueMemberB{Value: ct}
		expr += ", ssh_keys_ct = :ct"
	} else {
		expr += " REMOVE ssh_keys_ct"
	}
	in := &dynamodb.UpdateItemInput{
		TableName:                 &a.table,
		Key:                       key(pk),
		UpdateExpression:          aws.String(expr),
		ExpressionAttributeValues: vals,
	}
	if requireEmail {
		in.ConditionExpression = aws.String("attribute_exists(email)")
	}
	_, err := a.ddb.UpdateItem(ctx, in)
	return err
}

func (a *awsSSHKeyStore) MarkSSHSynced(ctx context.Context, user string, githubFPs []string, total int, at time.Time) error {
	_, err := a.ddb.UpdateItem(ctx, &dynamodb.UpdateItemInput{
		TableName:           &a.table,
		Key:                 key("USER#" + user),
		ConditionExpression: aws.String("attribute_exists(email)"),
		UpdateExpression:    aws.String("SET ssh_github_fps = :gfps, ssh_keys_count = :cnt, ssh_keys_sync_at = :at, ssh_keys_pending = :f"),
		ExpressionAttributeValues: map[string]types.AttributeValue{
			":gfps": s(strings.Join(githubFPs, ",")),
			":cnt":  n(int64(total)),
			":at":   n(at.Unix()),
			":f":    &types.AttributeValueMemberBOOL{Value: false},
		},
	})
	return err
}

func (a *awsSSHKeyStore) ClearPreSSHKeys(ctx context.Context, email string) error {
	// Expire by removing ciphertext and flags (gateway IAM has UpdateItem, not DeleteItem, on users table).
	_, err := a.ddb.UpdateItem(ctx, &dynamodb.UpdateItemInput{
		TableName:        &a.table,
		Key:              key("PRE#" + email),
		UpdateExpression: aws.String("REMOVE ssh_keys_ct, ssh_github_pull, ssh_manual_fps, ssh_keys_pending"),
	})
	return err
}

func boolAttr(item map[string]types.AttributeValue, k string) bool {
	if v, ok := item[k].(*types.AttributeValueMemberBOOL); ok {
		return v.Value
	}
	return false
}

func splitCSV(v string) []string {
	if strings.TrimSpace(v) == "" {
		return nil
	}
	parts := strings.Split(v, ",")
	out := make([]string, 0, len(parts))
	for _, p := range parts {
		if p = strings.TrimSpace(p); p != "" {
			out = append(out, p)
		}
	}
	return out
}

// --- GitHub public SSH key fetcher ---

type githubKeyFetcher func(ctx context.Context, login string) ([]ValidatedSSHKey, error)

func newGitHubKeyFetcher(apiURL string, client *http.Client) githubKeyFetcher {
	base := strings.TrimRight(apiURL, "/")
	if base == "" {
		base = "https://api.github.com"
	}
	if client == nil {
		client = &http.Client{Timeout: 15 * time.Second}
	}
	return func(ctx context.Context, login string) ([]ValidatedSSHKey, error) {
		if login == "" || login == "(unknown)" {
			return nil, errors.New("GitHub account is not connected")
		}
		u := base + "/users/" + url.PathEscape(login) + "/keys"
		req, err := http.NewRequestWithContext(ctx, http.MethodGet, u, nil) //nolint:gosec // base is fixed GitHub API config and login is path-escaped
		if err != nil {
			return nil, err
		}
		req.Header.Set("Accept", "application/vnd.github+json")
		req.Header.Set("X-GitHub-Api-Version", "2022-11-28")
		req.Header.Set("User-Agent", "quark8s-workspace-gateway")
		resp, err := client.Do(req) //nolint:gosec // req targets fixed GitHub API endpoint constructed above
		if err != nil {
			return nil, err
		}
		defer resp.Body.Close()
		body, _ := io.ReadAll(io.LimitReader(resp.Body, 256<<10))
		if resp.StatusCode != http.StatusOK {
			return nil, fmt.Errorf("GitHub keys API: HTTP %d", resp.StatusCode)
		}
		var raw []struct {
			ID  int64  `json:"id"`
			Key string `json:"key"`
		}
		if err := json.Unmarshal(body, &raw); err != nil {
			return nil, errors.New("GitHub keys response is not JSON")
		}
		var b strings.Builder
		for _, item := range raw {
			line := strings.TrimSpace(item.Key)
			if line == "" {
				continue
			}
			// Append a clean GitHub tag comment so the user can tell which keys came from GitHub.
			b.WriteString(line)
			b.WriteString(" github:")
			b.WriteString(login)
			b.WriteByte('#')
			b.WriteString(strconv.FormatInt(item.ID, 10))
			b.WriteByte('\n')
		}
		return ValidateAuthorizedKeys(b.String())
	}
}

// --- Gateway handlers & sync helpers ---

func (g *gateway) saveSSHKeys(w http.ResponseWriter, r *http.Request, email string) {
	ctx := r.Context()
	raw := r.PostFormValue("keys")
	githubPull := r.PostFormValue("github_pull") == "1"

	if ws, err := g.reg.Lookup(ctx, email); err != nil {
		g.render(w, email, nil, errText(err, "Looking up your workspace failed. Try again."))
		return
	} else if why := g.sshDenied(ctx, ws, storedGroups(groupList(r.Header.Values(g.groupsHeader)), g.admins)); why != "" {
		g.render(w, email, ws, why)
		return
	}
	manual, err := ValidateAuthorizedKeys(raw)
	if err != nil {
		ws, _ := g.reg.Lookup(ctx, email)
		g.render(w, email, ws, "Invalid SSH public key: "+err.Error())
		return
	}

	ws, err := g.reg.Lookup(ctx, email)
	if err != nil {
		g.render(w, email, nil, errText(err, "Looking up your workspace failed. Try again."))
		return
	}

	// Pre-creation save: store encrypted on PRE#<email> so provision() injects the keys when the workspace is created.
	if ws == nil {
		if err := g.sshKeys.SavePreSSHKeys(ctx, email, manual, githubPull); err != nil {
			g.render(w, email, nil, errText(err, "Saving SSH keys failed. Try again."))
			return
		}
		g.log(requestLog{Email: email, Action: "ssh-keys", Result: "saved-pre", Detail: fmt.Sprintf("manual=%d github_pull=%t", len(manual), githubPull)})
		g.renderNotice(w, email, nil, "", "SSH keys saved. They will be injected automatically when your workspace is created.")
		return
	}

	// Existing workspace: save encrypted to USER#<id>, then push immediately if RUNNING (or queue until next wake).
	if err := g.sshKeys.SaveSSHKeys(ctx, ws.User, manual, githubPull, true); err != nil {
		g.render(w, email, ws, errText(err, "Saving SSH keys failed. Try again."))
		return
	}
	ws.SSHGitHubPull = githubPull
	ws.SSHManualFPs = keyFingerprints(manual)
	ws.SSHKeysUpdated = time.Now()
	ws.SSHKeysPending = true

	if ws.Status != statusReady {
		g.log(requestLog{User: ws.User, Email: email, Action: "ssh-keys", Result: "saved-queued", Ref: ws.Ref})
		g.renderNotice(w, email, ws, "", "SSH keys saved. They will be applied as soon as your workspace is ready.")
		return
	}

	pushed, total, ghErr, pushErr := g.syncSSHKeysToWorkspace(ctx, ws, manual, githubPull, true)
	notice := formatSSHSyncNotice(pushed, total, githubPull, githubLogin(ws), ghErr, pushErr)
	res := "ok"
	if pushErr != nil {
		res = "queued"
	}
	g.log(requestLog{User: ws.User, Email: email, Action: "ssh-keys", Result: res, Ref: ws.Ref, Detail: fmt.Sprintf("total=%d pushed=%t", total, pushed)})
	g.renderNotice(w, email, ws, "", notice)
}

func (g *gateway) syncSSHKeysNow(w http.ResponseWriter, r *http.Request, email string) {
	ctx := r.Context()
	ws, err := g.reg.Lookup(ctx, email)
	if err != nil || ws == nil || ws.Status != statusReady {
		g.render(w, email, ws, errText(err, "Your workspace is not ready yet."))
		return
	}
	if why := g.sshDenied(ctx, ws, storedGroups(groupList(r.Header.Values(g.groupsHeader)), g.admins)); why != "" {
		g.render(w, email, ws, why)
		return
	}
	cfg, err := g.sshKeys.LoadSSHKeys(ctx, ws.User)
	if err != nil {
		g.render(w, email, ws, errText(err, "Loading saved SSH keys failed. Try again."))
		return
	}
	manual, err := ValidateAuthorizedKeys(strings.Join(cfg.ManualKeys, "\n"))
	if err != nil {
		g.render(w, email, ws, "Stored SSH keys could not be parsed: "+err.Error())
		return
	}
	pushed, total, ghErr, pushErr := g.syncSSHKeysToWorkspace(ctx, ws, manual, cfg.GitHubPull, true)
	notice := formatSSHSyncNotice(pushed, total, cfg.GitHubPull, githubLogin(ws), ghErr, pushErr)
	g.log(requestLog{User: ws.User, Email: email, Action: "ssh-keys-sync", Result: "ok", Ref: ws.Ref, Detail: fmt.Sprintf("total=%d pushed=%t", total, pushed)})
	g.renderNotice(w, email, ws, "", notice)
}

// syncSSHKeysToWorkspace merges manual + optional GitHub keys and pushes them to the workspace.
// When onlyIfRunning is true and the actor is suspended, it leaves ssh_keys_pending=true instead of waking the actor.
func (g *gateway) syncSSHKeysToWorkspace(
	ctx context.Context,
	ws *workspace,
	manual []ValidatedSSHKey,
	githubPull bool,
	onlyIfRunning bool,
) (pushed bool, total int, ghErr, pushErr error) {
	var ghKeys []ValidatedSSHKey
	if githubPull && githubLogin(ws) != "" && g.fetchGHKeys != nil {
		ghKeys, ghErr = g.fetchGHKeys(ctx, githubLogin(ws))
		if ghErr != nil {
			slog.Warn("fetch github ssh keys", "user", ws.User, "login", githubLogin(ws), "err", ghErr)
		}
	}
	merged := MergeAuthorizedKeys(manual, ghKeys)
	lines := make([]string, len(merged))
	for i, k := range merged {
		lines[i] = k.Line
	}
	total = len(lines)
	if ws.Name == "" { // the owner's: their extra workspaces get the same keys (extra.go)
		g.pushKeysToExtras(ctx, ws, lines, onlyIfRunning)
	}

	if onlyIfRunning && g.actorRunning != nil {
		running, err := g.actorRunning(ctx, ws.Ref)
		if err != nil {
			slog.Warn("check actor running for ssh sync", "user", ws.User, "err", err)
			return false, total, ghErr, err
		}
		if !running {
			return false, total, ghErr, nil
		}
	}

	if err := g.prov.AuthorizedKeys(ctx, ws.Ref, lines); err != nil {
		slog.Warn("push authorized_keys", "user", ws.User, "err", err)
		return false, total, ghErr, err
	}
	now := time.Now()
	ghFPs := keyFingerprints(ghKeys)
	if err := g.sshKeys.MarkSSHSynced(ctx, ws.User, ghFPs, total, now); err != nil {
		slog.Error("mark ssh synced", "user", ws.User, "err", err)
	}
	ws.SSHGitHubFPs = ghFPs
	ws.SSHKeysCount = total
	ws.SSHKeysSyncAt = now
	ws.SSHKeysPending = false
	return true, total, ghErr, nil
}

// applySSHKeysOnProvision migrates any pre-creation SSH keys (PRE#<email>) onto USER#<id> and pushes the effective
// authorized_keys into the freshly created workspace. Best effort so provisioning never fails on a transient GitHub outage.
func (g *gateway) applySSHKeysOnProvision(ctx context.Context, email string, ws *workspace) {
	if g.sshKeys == nil {
		return
	}
	cfg, err := g.sshKeys.LoadSSHKeys(ctx, ws.User)
	if err != nil {
		slog.Warn("load ssh keys on provision", "user", ws.User, "err", err)
	}
	if len(cfg.ManualKeys) == 0 && !cfg.GitHubPull {
		if pre, perr := g.sshKeys.LoadPreSSHKeys(ctx, email); perr == nil && (len(pre.ManualKeys) > 0 || pre.GitHubPull) {
			manual, verr := ValidateAuthorizedKeys(strings.Join(pre.ManualKeys, "\n"))
			if verr == nil {
				if serr := g.sshKeys.SaveSSHKeys(ctx, ws.User, manual, pre.GitHubPull, true); serr != nil {
					slog.Warn("migrate pre ssh keys", "user", ws.User, "err", serr)
				} else {
					_ = g.sshKeys.ClearPreSSHKeys(ctx, email)
					cfg = pre
				}
			}
		}
	}
	if len(cfg.ManualKeys) == 0 && !cfg.GitHubPull {
		return
	}
	manual, err := ValidateAuthorizedKeys(strings.Join(cfg.ManualKeys, "\n"))
	if err != nil {
		slog.Warn("parse ssh keys on provision", "user", ws.User, "err", err)
		return
	}
	_, _, _, _ = g.syncSSHKeysToWorkspace(ctx, ws, manual, cfg.GitHubPull, false)
}

// refreshSSHKeys runs asynchronously on workspace traffic / wake (alongside refreshHostLabel) when keys are pending
// or GitHub auto-pull is due for a periodic refresh.
func (g *gateway) refreshSSHKeys(ws *workspace) {
	if g.sshKeys == nil || ws == nil || ws.Status != statusReady {
		return
	}
	needsPull := ws.SSHGitHubPull && githubLogin(ws) != "" && time.Since(ws.SSHKeysSyncAt) >= sshSyncInterval
	if !ws.SSHKeysPending && !needsPull {
		return
	}
	g.mu.Lock()
	if last, ok := g.sshRefreshed[ws.User]; ok && !ws.SSHKeysPending && time.Since(last) < sshSyncInterval {
		g.mu.Unlock()
		return
	}
	g.sshRefreshed[ws.User] = time.Now()
	g.mu.Unlock()

	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	cfg, err := g.sshKeys.LoadSSHKeys(ctx, ws.User)
	if err != nil {
		slog.Warn("refresh ssh keys load", "user", ws.User, "err", err)
		return
	}
	manual, err := ValidateAuthorizedKeys(strings.Join(cfg.ManualKeys, "\n"))
	if err != nil {
		slog.Warn("refresh ssh keys parse", "user", ws.User, "err", err)
		return
	}
	_, _, _, _ = g.syncSSHKeysToWorkspace(ctx, ws, manual, cfg.GitHubPull, true)
}

func keyFingerprints(keys []ValidatedSSHKey) []string {
	out := make([]string, len(keys))
	for i, k := range keys {
		out[i] = k.Fingerprint
	}
	slices.Sort(out)
	return out
}

func formatSSHSyncNotice(pushed bool, total int, githubPull bool, ghLogin string, ghErr, pushErr error) string {
	var parts []string
	if pushed {
		if total == 0 {
			parts = append(parts, "Saved. All SSH keys were removed from your workspace.")
		} else {
			parts = append(parts, fmt.Sprintf("Saved and synced %d SSH key(s) to your workspace.", total))
		}
	} else if pushErr != nil {
		parts = append(parts, "Saved. Could not push to your workspace right now; keys will sync automatically on next wake.")
	} else {
		parts = append(parts, "Saved. Your workspace is currently paused; keys will sync automatically when it wakes.")
	}
	if githubPull && ghLogin == "" {
		parts = append(parts, "Connect GitHub to enable GitHub SSH key auto-pull.")
	} else if ghErr != nil {
		parts = append(parts, "Warning: fetching keys from GitHub failed ("+ghErr.Error()+"); manual keys were still applied.")
	}
	return strings.Join(parts, " ")
}
