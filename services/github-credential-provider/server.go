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
)

// actorTrustDomain is Substrate's resources.ActorSPIFFETrustDomain: spiffe://substrate-actor.local/actor/<atespace>/<name>.
const actorTrustDomain = "substrate-actor.local"

type server struct {
	credprovider.UnimplementedCredentialProviderServer
	tokens accessTokens
	bob    bobKeys
}

type bobKeys interface {
	BobKey(ctx context.Context, user string) (string, error) // errNoBobKey: none saved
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
	if uri != uriGitBasic && uri != uriAPI && uri != uriBob {
		slog.Warn("fetch denied: unknown uri", "user", user, "uri", uri)
		return nil, status.Error(codes.NotFound, "unknown credential URI")
	}
	var tok string
	if uri == uriBob {
		tok, err = s.bob.BobKey(ctx, user)
	} else {
		tok, err = s.tokens.Access(ctx, user)
	}
	switch {
	case errors.Is(err, errNotConnected), errors.Is(err, errReauth), errors.Is(err, errNoBobKey):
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
