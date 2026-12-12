// github-credential-provider: Substrate CredentialProvider (FetchSecret over mTLS) that hands atenet-egress the
// calling actor's user's GitHub App user token, so git and gh in a workspace act as that user while the token never
// enters the sandbox. Tokens come from the users table (written by workspace-gateway's /github/callback), are
// KMS-encrypted at rest and refreshed here with GitHub's single-use refresh tokens.
package main

import (
	"context"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"

	"github.com/aws/aws-sdk-go-v2/config"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb"
	"github.com/aws/aws-sdk-go-v2/service/kms"
	"github.com/aws/aws-sdk-go-v2/service/secretsmanager"
	"google.golang.org/grpc"
	"google.golang.org/grpc/credentials"

	"github-credential-provider/credprovider"
)

func env(k, def string) string {
	if v := os.Getenv(k); v != "" {
		return v
	}
	return def
}

func mustEnv(k string) string {
	v := os.Getenv(k)
	if v == "" {
		slog.Error("missing required env", "name", k)
		os.Exit(2)
	}
	return v
}

// appSecret is the subset of secret agent-platform/github-app this service needs.
type appSecret struct {
	ClientID     string `json:"client_id"`
	ClientSecret string `json:"client_secret"`
}

func loadAppSecret(ctx context.Context, sm *secretsmanager.Client, id, file string) (appSecret, error) {
	var body []byte
	if file != "" {
		var err error
		body, err = os.ReadFile(file) //nolint:gosec // file is operator-configured GITHUB_APP_SECRET_FILE
		if err != nil {
			return appSecret{}, err
		}
	} else {
		out, err := sm.GetSecretValue(ctx, &secretsmanager.GetSecretValueInput{SecretId: &id})
		if err != nil {
			return appSecret{}, err
		}
		if out.SecretString != nil {
			body = []byte(*out.SecretString)
		}
	}
	var s appSecret
	if err := json.Unmarshal(body, &s); err != nil || s.ClientID == "" || s.ClientSecret == "" {
		return appSecret{}, errors.New("secret lacks client_id/client_secret")
	}
	return s, nil
}

// serverTLS presents the pod's servicedns certificate (SAN github-credential-provider.agent-system.svc, which
// atenet-egress checks) and requires a podidentity client certificate carrying the egress gateway's SPIFFE ID.
// Files are re-read per handshake: kubelet rotates them in place.
func serverTLS(certFile, clientCAFile, callerID string) (*tls.Config, error) {
	loadPool := func() (*x509.CertPool, error) {
		pem, err := os.ReadFile(clientCAFile) //nolint:gosec // clientCAFile is mounted podidentity trust bundle path
		if err != nil {
			return nil, err
		}
		p := x509.NewCertPool()
		if !p.AppendCertsFromPEM(pem) {
			return nil, fmt.Errorf("no certificates in %s", clientCAFile)
		}
		return p, nil
	}
	loadCert := func(*tls.ClientHelloInfo) (*tls.Certificate, error) {
		b, err := os.ReadFile(certFile) //nolint:gosec // certFile is mounted servicedns cert bundle path
		if err != nil {
			return nil, err
		}
		c, err := tls.X509KeyPair(b, b) // credential bundle: key + chain in one PEM
		return &c, err
	}
	if _, err := loadPool(); err != nil { // fail fast on a missing projection
		return nil, err
	}
	if _, err := loadCert(nil); err != nil {
		return nil, err
	}
	return &tls.Config{GetConfigForClient: func(*tls.ClientHelloInfo) (*tls.Config, error) {
		pool, err := loadPool()
		if err != nil {
			return nil, err
		}
		return &tls.Config{MinVersion: tls.VersionTLS13, GetCertificate: loadCert, ClientAuth: tls.RequireAndVerifyClientCert,
			ClientCAs: pool, VerifyConnection: requireURISAN(callerID)}, nil
	}}, nil
}

func requireURISAN(want string) func(tls.ConnectionState) error {
	return func(cs tls.ConnectionState) error {
		if len(cs.PeerCertificates) == 0 {
			return errors.New("client certificate required")
		}
		for _, u := range cs.PeerCertificates[0].URIs {
			if u.String() == want {
				return nil
			}
		}
		return fmt.Errorf("client certificate is not %s", want)
	}
}

func main() {
	slog.SetDefault(slog.New(slog.NewJSONHandler(os.Stdout, nil)))
	ctx := context.Background()
	cfg, err := config.LoadDefaultConfig(ctx, config.WithRegion(env("AWS_REGION", "us-east-1")))
	if err != nil {
		slog.Error("aws config", "err", err)
		os.Exit(1)
	}
	app, err := loadAppSecret(ctx, secretsmanager.NewFromConfig(cfg),
		env("GITHUB_APP_SECRET_ID", "agent-platform/github-app"), os.Getenv("GITHUB_APP_SECRET_FILE"))
	if err != nil {
		slog.Error("github app secret", "err", err)
		os.Exit(1)
	}
	tlsCfg, err := serverTLS(env("SERVER_CERT", "/run/servicedns/credential-bundle.pem"),
		env("CLIENT_CA", "/run/podidentity/trust-bundle.pem"),
		env("CALLER_SPIFFE_ID", "spiffe://cluster.local/ns/ate-system/sa/atenet-egress"))
	if err != nil {
		slog.Error("tls", "err", err)
		os.Exit(1)
	}
	owner := make([]byte, 8)
	_, _ = rand.Read(owner)
	st := &awsStore{ddb: dynamodb.NewFromConfig(cfg), table: mustEnv("USERS_TABLE"), plain: map[string]cachedPair{}, keys: map[string]cachedPair{},
		seal: &sealer{kms: kms.NewFromConfig(cfg), keyID: mustEnv("KMS_KEY_ID")}}
	gh := &githubOAuth{tokenURL: env("GITHUB_TOKEN_URL", "https://github.com/login/oauth/access_token"),
		clientID: app.ClientID, clientSecret: app.ClientSecret, client: &http.Client{Timeout: 20 * time.Second}}

	tok := newTokens(st, gh, hex.EncodeToString(owner))
	srv := grpc.NewServer(grpc.Creds(credentials.NewTLS(tlsCfg)))
	credprovider.RegisterCredentialProviderServer(srv, &server{tokens: tok, keys: st})
	lis, err := (&net.ListenConfig{}).Listen(ctx, "tcp", env("LISTEN_ADDR", ":50051"))
	if err != nil {
		slog.Error("listen", "err", err)
		os.Exit(1)
	}
	// Plain HTTP health on its own port: kubelet probes can't present the client certificate gRPC requires.
	health := &http.Server{Addr: env("HEALTH_ADDR", ":9091"), ReadHeaderTimeout: 5 * time.Second,
		Handler: http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusOK) })}
	go func() { _ = health.ListenAndServe() }()

	go func() {
		ch := make(chan os.Signal, 1)
		signal.Notify(ch, syscall.SIGTERM, syscall.SIGINT)
		<-ch
		_ = health.Close()
		t := time.AfterFunc(10*time.Second, srv.Stop)
		srv.GracefulStop()
		t.Stop()
		tok.Wait() // bounded by leaseFor; terminationGracePeriodSeconds covers it
	}()
	slog.Info("listening", "addr", lis.Addr().String(), "provider", providerName)
	if err := srv.Serve(lis); err != nil {
		slog.Error("serve", "err", err)
		os.Exit(1)
	}
	tok.Wait()
}
