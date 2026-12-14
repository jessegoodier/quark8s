package main

import (
	"context"
	"encoding/base64"
	"errors"
	"log/slog"
	"net/url"
	"strings"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"github-credential-provider/credprovider"
)

// providerName is the host of the ate-secret:// URIs this provider serves and the `name` in atenet-egress's
// --credential-provider (scripts/install_substrate.py).
const providerName = "github.quark8s.internal"

// Credential URIs (k8s/workspaces/egress-policy.yaml). The URI never names a user: the user always comes from the
// actor SPIFFE ID the egress gateway verified, so an actor can only ever get its own user's token.
const (
	uriGitBasic = "ate-secret://" + providerName + "/user-token/git-basic" // github.com, policy prefix "Basic "
	uriAPI      = "ate-secret://" + providerName + "/user-token/api"       // api.github.com, policy prefix "token "
	// The user's Bob API key (workspace-gateway bob.go), api.us-east.bob.ibm.com, policy prefix "apikey ".
	// Served here, not by a provider of its own, so atenet-egress keeps a single --credential-provider.
	uriBob = "ate-secret://" + providerName + "/bob/api-key"
	// The user's Kiro API key (workspace-gateway kiro.go), Kiro's hosts in k8s/workspaces/egress-rules-kiro-api-key.yaml,
	// policy prefix "Bearer ". Only users who saved one have that rule.
	uriKiro = "ate-secret://" + providerName + "/kiro/api-key"
	// The user's OpenRouter API key (workspace-gateway openrouter.go), OpenRouter's hosts in
	// k8s/workspaces/egress-rules-openrouter.yaml, policy prefix "Bearer ". Only users who saved one have that rule.
	uriOpenRouter = "ate-secret://" + providerName + "/openrouter/api-key"
	// The user's Anthropic API key (workspace-gateway anthropic.go), api.anthropic.com in
	// k8s/workspaces/egress-rules-anthropic.yaml, x-api-key header (no prefix). Only users who saved one have that rule.
	uriAnthropic = "ate-secret://" + providerName + "/anthropic/api-key"
	// The user's OpenAI API key (workspace-gateway openai.go), api.openai.com in
	// k8s/workspaces/egress-rules-openai.yaml, policy prefix "Bearer ". Only users who saved one have that rule.
	uriOpenAI = "ate-secret://" + providerName + "/openai/api-key"
)

// apiKeyURIs are the per-user API keys served, by URI: returned as saved, the policy adds the prefix.
var apiKeyURIs = map[string]apiKeyKind{
	uriBob:        bobAPIKey,
	uriKiro:       kiroAPIKey,
	uriOpenRouter: openrouterAPIKey,
	uriAnthropic:  anthropicAPIKey,
	uriOpenAI:     openaiAPIKey,
}

// actorTrustDomain is Substrate's resources.ActorSPIFFETrustDomain: spiffe://substrate-actor.local/actor/<atespace>/<name>.
const actorTrustDomain = "substrate-actor.local"

type server struct {
	credprovider.UnimplementedCredentialProviderServer
	tokens accessTokens
	keys   apiKeys
}

type apiKeys interface {
	APIKey(ctx context.Context, user string, kind apiKeyKind) (string, error) // errNoAPIKey: none saved
}

type accessTokens interface {
	Access(ctx context.Context, user string) (string, error)
}

// userFromActorSPIFFEID maps an actor to its user the same way bedrock-finops-proxy does: atespace u-<id> -> <id>.
func userFromActorSPIFFEID(id string) (string, error) {
	u, err := url.Parse(id)
	if err != nil || u.Scheme != "spiffe" || u.Host != actorTrustDomain {
		return "", errors.New("not an actor SPIFFE ID")
	}
	parts := strings.Split(strings.TrimPrefix(u.Path, "/"), "/")
	if len(parts) != 3 || parts[0] != "actor" || parts[2] == "" {
		return "", errors.New("not an actor SPIFFE ID")
	}
	user, ok := strings.CutPrefix(parts[1], "u-")
	if !ok || !dnsLabel.MatchString(parts[1]) || user == "" {
		return "", errors.New("actor is not in a user atespace (u-<id>)")
	}
	return user, nil
}

func (s *server) FetchSecret(ctx context.Context, req *credprovider.FetchSecretRequest) (*credprovider.FetchSecretResponse, error) {
	user, err := userFromActorSPIFFEID(req.GetActorSpiffeId())
	if err != nil {
		slog.Warn("fetch denied", "actor", req.GetActorSpiffeId(), "err", err)
		return nil, status.Error(codes.PermissionDenied, err.Error())
	}
	uri := req.GetUri()
	var tok string
	if kind, ok := apiKeyURIs[uri]; ok {
		tok, err = s.keys.APIKey(ctx, user, kind)
	} else if uri == uriGitBasic || uri == uriAPI {
		tok, err = s.tokens.Access(ctx, user)
	} else {
		slog.Warn("fetch denied: unknown uri", "user", user, "uri", uri)
		return nil, status.Error(codes.NotFound, "unknown credential URI")
	}
	switch {
	case errors.Is(err, errNotConnected), errors.Is(err, errReauth), errors.Is(err, errNoAPIKey):
		slog.Info("fetch denied", "user", user, "uri", uri, "reason", err.Error())
		return nil, status.Error(codes.NotFound, err.Error()) // egress answers 403
	case err != nil:
		slog.Error("fetch failed", "user", user, "uri", uri, "err", err)
		return nil, status.Error(codes.Unavailable, "token unavailable") // egress answers 503 (retryable)
	}
	slog.Debug("fetch", "user", user, "uri", uri)
	if uri == uriGitBasic {
		// git sends HTTP Basic; GitHub takes the user token as the password with any username.
		tok = base64.StdEncoding.EncodeToString([]byte("x-access-token:" + tok))
	}
	return &credprovider.FetchSecretResponse{OpaqueBytes: []byte(tok)}, nil
}
