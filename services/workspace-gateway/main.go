// workspace-gateway sits behind oauth2-proxy and forwards each signed-in user (HTTP and WebSocket) to their own Quark
// actor through atenet-router's CONNECT-TLS listener. Self-service create + pairing (/quark8s/*) is in onboard.go,
// GitHub OAuth onboarding (/github/*) in github.go, and idle suspend in idle.go.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"os"
	"os/signal"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/config"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb"
	"github.com/aws/aws-sdk-go-v2/service/kms"
	"github.com/aws/aws-sdk-go-v2/service/secretsmanager"
	ateapi "go.ate.dev/substrate/api/ateapi/v1"
)

func env(k, def string) string {
	if v := os.Getenv(k); v != "" {
		return v
	}
	return def
}

// setupGitHub reads the app's OAuth client from a mounted secret or Secrets Manager at startup.
func setupGitHub(cfg aws.Config, secretID, secretFile string) (*githubConnect, error) {
	var body []byte
	if secretFile != "" {
		var err error
		body, err = os.ReadFile(secretFile) //nolint:gosec // secretFile is operator-configured GITHUB_APP_SECRET_FILE
		if err != nil {
			return nil, err
		}
	} else {
		out, err := secretsmanager.NewFromConfig(cfg).GetSecretValue(context.Background(), &secretsmanager.GetSecretValueInput{SecretId: &secretID})
		if err != nil {
			return nil, err
		}
		body = []byte(aws.ToString(out.SecretString))
	}
	var s struct {
		ClientID     string `json:"client_id"`
		ClientSecret string `json:"client_secret"`
		Slug         string `json:"slug"`
	}
	if err := json.Unmarshal(body, &s); err != nil || s.ClientID == "" || s.ClientSecret == "" {
		return nil, errors.New("secret lacks client_id/client_secret")
	}
	st := &awsTokenStore{ddb: dynamodb.NewFromConfig(cfg), kms: kms.NewFromConfig(cfg),
		table: env("USERS_TABLE", ""), keyID: env("GITHUB_TOKEN_KMS_KEY", "")}
	if st.table == "" || st.keyID == "" {
		return nil, errors.New("USERS_TABLE and GITHUB_TOKEN_KMS_KEY are required for GitHub")
	}
	pub, err := parsePublicURLs(env("PUBLIC_URL", "")) // required with GITHUB_APP_SECRET_ID
	if err != nil {
		return nil, err
	}
	return newGitHubConnect(s.ClientID, s.ClientSecret, s.Slug, pub, st), nil
}

// idleFromEnv reads IDLE_TIMEOUT (default 30m; 0 turns idle suspend off), IDLE_TIMEOUT_MAX (4h, the ceiling for
// users' choices) and IDLE_CHECK_EVERY (1m; also how often evictions are checked, so at most 5m of the 30-minute window).
func idleFromEnv() (idleConfig, error) {
	var c idleConfig
	var errs []error
	for _, v := range []struct {
		name, def string
		to        *time.Duration
	}{
		{"IDLE_TIMEOUT", "30m", &c.def},
		{"IDLE_TIMEOUT_MAX", "4h", &c.max},
		{"IDLE_CHECK_EVERY", "1m", &c.every},
		{"SSO_STALE_AFTER", "24h", &c.ssoStaleAfter},
	} {
		d, err := time.ParseDuration(env(v.name, v.def))
		if err != nil || d < 0 {
			errs = append(errs, fmt.Errorf("bad %s", v.name))
		}
		*v.to = d
	}
	if c.every < 10*time.Second || c.every > 5*time.Minute {
		errs = append(errs, errors.New("IDLE_CHECK_EVERY must be 10s to 5m"))
	}
	if c.def > 0 && c.max < c.def {
		errs = append(errs, errors.New("IDLE_TIMEOUT_MAX must be at least IDLE_TIMEOUT"))
	}
	return c, errors.Join(errs...)
}

func routerDialerFromEnv(resumeWait time.Duration) *routerDialer {
	return &routerDialer{
		addr:       env("ROUTER_ADDR", "atenet-router.ate-system.svc:8444"),
		serverName: env("ROUTER_SERVER_NAME", "atenet-router.ate-system.svc"),
		certFile:   env("ROUTER_CLIENT_CERT", "/var/run/router-client/credential-bundle.pem"),
		caFile:     env("ROUTER_CA", "/var/run/router-client/router-ca.pem"),
		resumeWait: resumeWait,
	}
}

func main() {
	slog.SetDefault(slog.New(slog.NewJSONHandler(os.Stdout, nil)))
	if len(os.Args) > 1 { // the same image runs the SSH gateway (ssh_gateway.go)
		err := fmt.Errorf("unknown command %q", os.Args[1])
		if os.Args[1] == "ssh" {
			err = sshMain()
		}
		if err != nil {
			slog.Error("ssh gateway", "err", err)
			os.Exit(2)
		}
		return
	}
	port, err1 := strconv.Atoi(env("ACTOR_PORT", "8080"))
	pairPort, err2 := strconv.Atoi(env("PAIRING_PORT", "8081"))
	limit, err3 := strconv.Atoi(env("WORKSPACE_CAP", "10"))
	if err := errors.Join(err1, err2, err3); err != nil {
		slog.Error("bad ACTOR_PORT/PAIRING_PORT/WORKSPACE_CAP", "err", err)
		os.Exit(2)
	}
	users, reqs := env("USERS_TABLE", ""), env("REQUESTS_TABLE", "")
	if users == "" || reqs == "" {
		slog.Error("USERS_TABLE and REQUESTS_TABLE are required")
		os.Exit(2)
	}
	cfg, err := config.LoadDefaultConfig(context.Background(), config.WithRegion(env("AWS_REGION", "us-east-1")))
	if err != nil {
		slog.Error("aws config", "err", err)
		os.Exit(1)
	}
	resumeWait, err := time.ParseDuration(env("RESUME_WAIT", "90s"))
	if err != nil {
		slog.Error("bad RESUME_WAIT")
		os.Exit(2)
	}
	d := routerDialerFromEnv(resumeWait)
	if _, err := d.tlsConfig(); err != nil { // fail fast on a missing projected volume
		slog.Error("router tls", "err", err)
		os.Exit(1)
	}
	reg := &ddbRegistry{ddb: dynamodb.NewFromConfig(cfg), users: users, reqs: reqs, limit: limit, now: time.Now, requestLogDays: 90}
	prov := &ateProvisioner{
		addr:        env("ATE_API_ADDR", "api.ate-system.svc:443"),
		serverName:  env("ATE_API_SERVER_NAME", "api.ate-system.svc"),
		caFile:      env("ATE_API_CA", d.caFile), // same servicedns signer as the router
		tokenFile:   env("ATE_API_TOKEN", "/var/run/ate-api/token"),
		templateDir: env("WORKSPACE_TEMPLATE_DIR", "/etc/workspace-gateway"),
		egressFile:  env("WORKSPACE_EGRESS_POLICY", "/etc/workspace-gateway/egress-policy.yaml"),
		image:       os.Getenv("WORKSPACE_IMAGE"),
		pairPort:    pairPort,
		pair:        &http.Client{Transport: &http.Transport{DialContext: d.DialContext}, Timeout: 2 * time.Minute},
		pollEvery:   2 * time.Second,
	}
	d.revert = prov.Revert
	g := newGateway(env("EMAIL_HEADER", "X-Forwarded-Email"), reg, prov, port, d)
	g.waker = prov // waking.go: wake suspended workspaces with a status page instead of a held request
	g.templateDir = prov.templateDir
	g.liveTemplate = func(ctx context.Context, ref actorRef) (string, error) {
		a, err := prov.Actor(ctx, ref)
		return a.GetActorTemplate().GetName(), err
	}
	g.upgrader = prov
	if g.changes, err = loadChangelog(prov.templateDir); err != nil { // dashboard.go: versions without notes
		slog.Error("changelog", "err", err)
	}
	if g.personas, err = loadPersonas(prov.templateDir, envDefaultPersona()); err != nil {
		slog.Error("personas", "err", err)
		os.Exit(2)
	}
	g.bedrockGroups = parseAdminGroups(os.Getenv("BEDROCK_GROUPS"))
	if g.teams, err = parseTeams(os.Getenv("PERSONA_GROUPS"), g.personas); err != nil {
		slog.Error("personas", "err", err)
		os.Exit(2)
	}
	g.groupsHeader = env("GROUPS_HEADER", g.groupsHeader)
	if g.idToken, err = idTokenCheckFromEnv(); err != nil { // idtoken.go
		slog.Error("id token check", "err", err)
		os.Exit(2)
	}
	g.admins = parseAdminGroups(env("ADMIN_GROUPS", defaultAdminGroups))
	g.multi = parseAdminGroups(env("MULTI_WORKSPACE_GROUPS", defaultMultiWorkspaceGroups))
	if v := os.Getenv("PROMETHEUS_URL"); v != "" {
		prom, err := newPromClient(v)
		if err != nil {
			slog.Error("prometheus", "err", err)
			os.Exit(2)
		}
		g.resources = newResourceSource(prom)
	}
	if id, file := os.Getenv("GITHUB_APP_SECRET_ID"), os.Getenv("GITHUB_APP_SECRET_FILE"); id != "" || file != "" {
		gh, err := setupGitHub(cfg, id, file)
		if err != nil {
			slog.Error("github", "err", err)
			os.Exit(1)
		}
		g.github = gh
	}
	// Bob and Kiro API keys and SSH authorized_keys share the GitHub token KMS key with distinct encryption-context
	// purposes (bob-api-key, kiro-api-key: Encrypt only; ssh-authorized-keys: Encrypt+Decrypt; IAM in github.tf).
	if k := os.Getenv("GITHUB_TOKEN_KMS_KEY"); k != "" {
		ddbClient := dynamodb.NewFromConfig(cfg)
		kmsClient := kms.NewFromConfig(cfg)
		g.bob = &awsAPIKeys{kind: bobAPIKey, ddb: ddbClient, kms: kmsClient, table: users, keyID: k}
		if prov.hasKiroRules() { // absent on clusters without github-credential-provider
			g.kiro = &awsAPIKeys{kind: kiroAPIKey, ddb: ddbClient, kms: kmsClient, table: users, keyID: k}
		}
		if prov.hasOpenRouterRules() { // absent on clusters without github-credential-provider
			g.openrouter = &awsAPIKeys{kind: openrouterAPIKey, ddb: ddbClient, kms: kmsClient, table: users, keyID: k}
		}
		if prov.hasAnthropicRules() { // absent on clusters without github-credential-provider
			g.anthropic = &awsAPIKeys{kind: anthropicAPIKey, ddb: ddbClient, kms: kmsClient, table: users, keyID: k}
		}
		if prov.hasOpenAIRules() { // absent on clusters without github-credential-provider
			g.openai = &awsAPIKeys{kind: openaiAPIKey, ddb: ddbClient, kms: kmsClient, table: users, keyID: k}
		}
		g.sshKeys = &awsSSHKeyStore{ddb: ddbClient, kms: kmsClient, table: users, keyID: k, now: time.Now}
		g.fetchGHKeys = newGitHubKeyFetcher("https://api.github.com", nil)
		g.actorRunning = func(ctx context.Context, ref actorRef) (bool, error) {
			st, err := prov.ActorState(ctx, ref)
			return st == ateapi.ActorState_ACTOR_STATE_RUNNING, err
		}
		if g.github != nil {
			g.github.onConnect = func(user, _ string) {
				ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
				defer cancel()
				ws, err := reg.LookupUser(ctx, user)
				if err != nil || ws == nil || ws.Status != statusReady || !ws.SSHGitHubPull {
					return
				}
				cfg, err := g.sshKeys.LoadSSHKeys(ctx, ws.User)
				if err != nil {
					return
				}
				manual, err := ValidateAuthorizedKeys(strings.Join(cfg.ManualKeys, "\n"))
				if err != nil {
					return
				}
				_, _, _, _ = g.syncSSHKeysToWorkspace(ctx, ws, manual, true, true)
			}
		}
	}
	// Who may use SSH, and where (ssh_policy.go). The SSH gateway itself is another Deployment (ssh_gateway.go).
	if g.sshMode, err = parseSSHMode(os.Getenv("SSH_ACCESS")); err != nil {
		slog.Error("ssh", "err", err)
		os.Exit(2)
	}
	g.sshHost, g.sshPort, g.sshPolicy = os.Getenv("SSH_HOST"), env("SSH_PORT", "22"), reg
	// Unset until the VPC-level VPN gives the apps a private path to workspaces.
	g.appHost = os.Getenv("APP_WORKSPACE_HOST")
	// /quark8s/admin (admin.go) reads bedrock-finops-proxy's tables too; off unless both are set.
	if ledger, rt := os.Getenv("LEDGER_TABLE"), os.Getenv("REALTIME_TABLE"); ledger != "" && rt != "" {
		dl, err := strconv.ParseFloat(env("DEFAULT_DAILY_LIMIT_USD", "10"), 64)
		if err != nil {
			slog.Error("bad DEFAULT_DAILY_LIMIT_USD")
			os.Exit(2)
		}
		g.admin = &adminSource{ddb: dynamodb.NewFromConfig(cfg), users: users, reqs: reqs, ledger: ledger, realtime: rt,
			cap: limit, defaultLimit: dl, now: time.Now, templateDir: prov.templateDir, actor: prov.Actor}
	}

	idle, err := idleFromEnv()
	if err != nil {
		slog.Error("idle", "err", err)
		os.Exit(2)
	}
	ctx, stop := context.WithCancel(context.Background())
	defer stop()
	// The controller always runs: with idle suspend off it still suspends evicted workspaces (idle.go).
	rt := os.Getenv("REALTIME_TABLE")
	if idle.def > 0 {
		g.idle = &idle
	}
	host, _ := os.Hostname()
	ctl := &idleController{cfg: idle, actors: prov, log: g.log, holder: host, now: time.Now,
		store: &ddbIdleStore{ddb: dynamodb.NewFromConfig(cfg), users: users, realtime: rt, now: time.Now}}
	if g.sshKeys != nil && g.sshMode != sshDisabled {
		ctl.onAwake = g.pushSSHKeysOnWake
	}
	ctlDone := make(chan struct{})
	go func() { defer close(ctlDone); ctl.run(ctx) }()

	// No WriteTimeout/ReadTimeout: WebSockets and streamed turns are long-lived.
	srv := &http.Server{Addr: env("LISTEN_ADDR", ":8080"), Handler: g, ReadHeaderTimeout: 10 * time.Second, IdleTimeout: 2 * time.Minute}
	drained := make(chan struct{})
	go func() {
		defer close(drained)
		ch := make(chan os.Signal, 1)
		signal.Notify(ch, syscall.SIGTERM, syscall.SIGINT)
		<-ch
		stop() // the idle controller: it releases its lease, so the other replica takes over at its next tick
		select {
		case <-ctlDone:
		case <-time.After(5 * time.Second):
		}
		// Shutdown does not wait for upgraded (WebSocket) connections; clients reconnect to the other replica.
		ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
		defer cancel()
		_ = srv.Shutdown(ctx)
	}()
	slog.Info("listening", "addr", srv.Addr, "router", d.addr, "workspace_cap", limit, "email_header", g.emailHeader,
		"github", g.github != nil, "bob_keys", g.bob != nil, "kiro_keys", g.kiro != nil, "app_host", g.appHost, "ssh_access", g.sshMode,
		"id_token_enforce", g.idToken.enforce, "idle_timeout", idle.def, "idle_timeout_max", idle.max, "sso_stale_after", idle.ssoStaleAfter)
	if err := srv.ListenAndServe(); !errors.Is(err, http.ErrServerClosed) {
		slog.Error("serve", "err", err)
		os.Exit(1)
	}
	<-drained
}
