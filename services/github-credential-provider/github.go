package main

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strings"
	"time"
)

// githubOAuth refreshes user access tokens (docs/github-app.md: 8 h access, 6 month single-use refresh tokens).
type githubOAuth struct {
	tokenURL               string // https://github.com/login/oauth/access_token
	clientID, clientSecret string
	client                 *http.Client
}

func (g *githubOAuth) Refresh(ctx context.Context, refreshToken string) (tokenPair, error) {
	form := url.Values{"client_id": {g.clientID}, "client_secret": {g.clientSecret},
		"grant_type": {"refresh_token"}, "refresh_token": {refreshToken}}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, g.tokenURL, strings.NewReader(form.Encode()))
	if err != nil {
		return tokenPair{}, err
	}
	req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	req.Header.Set("Accept", "application/json")
	resp, err := g.client.Do(req)
	if err != nil {
		return tokenPair{}, err
	}
	defer resp.Body.Close()
	body, _ := io.ReadAll(io.LimitReader(resp.Body, 64<<10))
	if resp.StatusCode != http.StatusOK {
		return tokenPair{}, fmt.Errorf("github token endpoint: HTTP %d", resp.StatusCode)
	}
	return parseTokenResponse(body)
}

// parseTokenResponse reads GitHub's token response; errors come back as HTTP 200 with an "error" field.
// Error messages never include the body (it carries tokens on success).
func parseTokenResponse(body []byte) (tokenPair, error) {
	var r struct {
		AccessToken           string `json:"access_token"`
		ExpiresIn             int64  `json:"expires_in"`
		RefreshToken          string `json:"refresh_token"`
		RefreshTokenExpiresIn int64  `json:"refresh_token_expires_in"`
		Error                 string `json:"error"`
	}
	if err := json.Unmarshal(body, &r); err != nil {
		return tokenPair{}, fmt.Errorf("github token response is not JSON")
	}
	switch {
	case r.Error == "bad_refresh_token" || r.Error == "bad_verification_code":
		return tokenPair{}, fmt.Errorf("%w (%s)", errBadRefresh, r.Error)
	case r.Error != "":
		return tokenPair{}, fmt.Errorf("github token endpoint: %s", r.Error)
	case r.AccessToken == "" || r.RefreshToken == "" || r.ExpiresIn <= 0 || r.RefreshTokenExpiresIn <= 0:
		// Without a refresh token the app has token expiration off; this service relies on it being on.
		return tokenPair{}, fmt.Errorf("github token response lacks an expiring access/refresh pair")
	}
	return tokenPair{Access: r.AccessToken, Refresh: r.RefreshToken,
		AccessExpiresIn: time.Duration(r.ExpiresIn) * time.Second, RefreshExpires: time.Duration(r.RefreshTokenExpiresIn) * time.Second}, nil
}
