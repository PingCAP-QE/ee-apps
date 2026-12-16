// Package githubauth provides an HTTP transport that mints repository-scoped
// GitHub App installation tokens from the in-cluster token broker.
package githubauth

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"sort"
	"strings"
	"sync"
	"time"
)

const (
	defaultTokenFile     = "/var/run/secrets/kubernetes.io/serviceaccount/token"
	defaultBrokerTimeout = 10 * time.Second
	tokenSafetyMargin    = 5 * time.Minute
)

// Config controls the broker-backed transport.
type Config struct {
	// BrokerURL is the base URL of the token broker. Empty disables the broker
	// and makes the transport use FallbackToken.
	BrokerURL string
	// TokenFile contains the caller ServiceAccount token. Defaults to the
	// in-cluster projected token path.
	TokenFile string
	// FallbackToken is used when the broker is disabled, the request is not
	// repository-scoped, or the App broker has a non-authorization failure.
	// GSA delegation failures never use it. It may be empty.
	FallbackToken string
	// Repo pins every GitHub API request to this repository. When set, the
	// token is minted once for Repo and Permissions, regardless of the request
	// path, which also covers endpoints outside /repos/{owner}/{repo} (for
	// example /orgs/{org}/members) and endpoints whose permission cannot be
	// derived from the path.
	Repo string
	// Permissions is the permission set requested when Repo is set. Empty means
	// the broker's default (contents: read).
	Permissions map[string]string
	// OnFallback, when set, is called every time the broker request fails and
	// FallbackToken is used instead.
	OnFallback func(repo string, err error)
	// Base is the transport used for GitHub API requests. Broker requests use
	// the default transport.
	Base http.RoundTripper
}

// Transport adds a repository-scoped GitHub token to outgoing API requests.
type Transport struct {
	brokerURL     string
	tokenFile     string
	fallbackToken string
	pinnedRepo    string
	pinnedPerms   map[string]string
	onFallback    func(repo string, err error)
	base          http.RoundTripper
	brokerClient  *http.Client

	mu    sync.Mutex
	cache map[string]cachedToken
}

// DelegationError reports a terminal GSA exchange failure. Callers may retry
// the broker, but must not substitute another GitHub credential.
type DelegationError struct{}

func (*DelegationError) Error() string { return "GSA credential service unavailable" }

type cachedToken struct {
	value      string
	validUntil time.Time
}

type brokerResponse struct {
	Source    string    `json:"source"`
	Token     string    `json:"token"`
	ExpiresAt time.Time `json:"expires_at"`
}

// NewTransport returns a transport configured from cfg.
func NewTransport(cfg Config) *Transport {
	base := cfg.Base
	if base == nil {
		base = http.DefaultTransport
	}
	tokenFile := cfg.TokenFile
	if tokenFile == "" {
		tokenFile = defaultTokenFile
	}
	return &Transport{
		brokerURL:     strings.TrimRight(cfg.BrokerURL, "/"),
		tokenFile:     tokenFile,
		fallbackToken: cfg.FallbackToken,
		pinnedRepo:    strings.Trim(strings.TrimSpace(cfg.Repo), "/"),
		pinnedPerms:   copyPermissions(cfg.Permissions),
		onFallback:    cfg.OnFallback,
		base:          base,
		brokerClient: &http.Client{
			Timeout:   defaultBrokerTimeout,
			Transport: http.DefaultTransport,
		},
		cache: map[string]cachedToken{},
	}
}

func copyPermissions(permissions map[string]string) map[string]string {
	if len(permissions) == 0 {
		return nil
	}
	out := make(map[string]string, len(permissions))
	for name, level := range permissions {
		out[name] = level
	}
	return out
}

// DenialError reports that the broker refused this caller for this repository
// or permission set. A denial is an authorization answer, not a transient
// failure, so it is never downgraded to a static token: doing that would turn
// "the broker said no" into "here is a full-scope PAT".
type DenialError struct {
	StatusCode int
	Message    string
}

func (e *DenialError) Error() string {
	if e.Message == "" {
		return fmt.Sprintf("token broker denied the request with HTTP %d", e.StatusCode)
	}
	return fmt.Sprintf("token broker denied the request with HTTP %d: %s", e.StatusCode, e.Message)
}

// RoundTrip implements http.RoundTripper.
func (t *Transport) RoundTrip(req *http.Request) (*http.Response, error) {
	repo, scoped := repositoryFromPath(req.URL.Path)
	perms := permissionsForRequest(req.Method, req.URL.Path)
	token, err := t.tokenFor(req.Context(), req, repo, scoped, perms)
	if err != nil {
		return nil, err
	}

	out := req.Clone(req.Context())
	if token != "" && out.Header.Get("Authorization") == "" {
		out.Header.Set("Authorization", "Bearer "+token)
	}
	return t.base.RoundTrip(out)
}

func (t *Transport) tokenFor(ctx context.Context, req *http.Request, repo string, scoped bool, perms map[string]string) (string, error) {
	if t.pinnedRepo != "" {
		repo, scoped, perms = t.pinnedRepo, true, t.pinnedPerms
	}
	if t.brokerURL == "" || !scoped || !strings.EqualFold(req.URL.Hostname(), "api.github.com") {
		return t.fallbackToken, nil
	}

	key := cacheKeyFor(repo, perms)
	now := time.Now()
	t.mu.Lock()
	cached, ok := t.cache[key]
	t.mu.Unlock()
	if ok && now.Before(cached.validUntil) {
		return cached.value, nil
	}

	token, expiresAt, err := t.mint(ctx, repo, perms)
	if err != nil {
		var denial *DenialError
		var delegation *DelegationError
		if errors.As(err, &denial) || errors.As(err, &delegation) {
			return "", err
		}
		if t.fallbackToken != "" {
			if t.onFallback != nil {
				t.onFallback(repo, err)
			}
			return t.fallbackToken, nil
		}
		return "", err
	}
	if expiresAt.After(now.Add(tokenSafetyMargin)) {
		t.mu.Lock()
		t.cache[key] = cachedToken{value: token, validUntil: expiresAt.Add(-tokenSafetyMargin)}
		t.mu.Unlock()
	}
	return token, nil
}

// cacheKeyFor builds a stable cache key for a repository and permission set.
// The key must include every permission because a token minted for one
// permission set cannot serve a request that needs another.
func cacheKeyFor(repo string, perms map[string]string) string {
	if len(perms) == 0 {
		return repo + "|"
	}
	names := make([]string, 0, len(perms))
	for name := range perms {
		names = append(names, name)
	}
	sort.Strings(names)

	var b strings.Builder
	b.WriteString(repo)
	for _, name := range names {
		b.WriteString("|")
		b.WriteString(name)
		b.WriteString("=")
		b.WriteString(perms[name])
	}
	return b.String()
}

func (t *Transport) mint(ctx context.Context, repo string, perms map[string]string) (string, time.Time, error) {
	saToken, err := os.ReadFile(t.tokenFile)
	if err != nil {
		return "", time.Time{}, fmt.Errorf("read broker caller token: %w", err)
	}
	caller := strings.TrimSpace(string(saToken))
	if caller == "" {
		return "", time.Time{}, fmt.Errorf("broker caller token is empty")
	}

	payload, err := json.Marshal(map[string]any{
		"repo":        repo,
		"permissions": perms,
	})
	if err != nil {
		return "", time.Time{}, fmt.Errorf("encode broker request: %w", err)
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, t.brokerURL+"/v1/token", bytes.NewReader(payload))
	if err != nil {
		return "", time.Time{}, fmt.Errorf("build broker request: %w", err)
	}
	req.Header.Set("Authorization", "Bearer "+caller)
	req.Header.Set("Content-Type", "application/json")

	resp, err := t.brokerClient.Do(req)
	if err != nil {
		return "", time.Time{}, fmt.Errorf("call token broker: %w", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK && resp.Header.Get("goa-error") == "gsa_unavailable" {
		return "", time.Time{}, &DelegationError{}
	}
	body, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	// The status is an authorization decision even if its body is truncated.
	if resp.StatusCode == http.StatusUnauthorized || resp.StatusCode == http.StatusForbidden {
		return "", time.Time{}, &DenialError{StatusCode: resp.StatusCode, Message: strings.TrimSpace(string(body))}
	}
	if err != nil {
		return "", time.Time{}, fmt.Errorf("read broker response: %w", err)
	}
	if resp.StatusCode != http.StatusOK {
		return "", time.Time{}, fmt.Errorf("token broker returned HTTP %d: %s", resp.StatusCode, strings.TrimSpace(string(body)))
	}

	var out brokerResponse
	if err := json.Unmarshal(body, &out); err != nil {
		return "", time.Time{}, fmt.Errorf("decode broker response: %w", err)
	}
	if out.Token == "" {
		return "", time.Time{}, fmt.Errorf("token broker returned an empty token")
	}
	if out.Source == "gsa" {
		// GSA returns the original source PAT. Neither omitted expiry nor a
		// future response change may turn it into a cacheable App token.
		return out.Token, time.Time{}, nil
	}
	if out.ExpiresAt.IsZero() {
		out.ExpiresAt = time.Now().Add(50 * time.Minute)
	}
	return out.Token, out.ExpiresAt, nil
}

// repositoryFromPath extracts owner/repo from /repos/{owner}/{repo}/... paths.
func repositoryFromPath(path string) (string, bool) {
	parts := strings.Split(strings.Trim(path, "/"), "/")
	if len(parts) < 3 || parts[0] != "repos" || parts[1] == "" || parts[2] == "" {
		return "", false
	}
	return parts[1] + "/" + parts[2], true
}

// permissionsForRequest selects the narrowest GitHub App permission needed
// for a repository-scoped API request.
func permissionsForRequest(method, path string) map[string]string {
	level := "write"
	if method == http.MethodGet || method == http.MethodHead {
		level = "read"
	}

	resource := repositoryResource(path)
	switch {
	case hasPathSegment(resource, "pulls"):
		return map[string]string{"pull_requests": level}
	case hasPathSegment(resource, "issues"):
		return map[string]string{"issues": level}
	case hasPathSegment(resource, "actions"):
		return map[string]string{"actions": level}
	default:
		return map[string]string{"contents": level}
	}
}

func repositoryResource(path string) string {
	parts := strings.Split(strings.Trim(path, "/"), "/")
	if len(parts) < 3 || parts[0] != "repos" {
		return ""
	}
	return strings.Join(parts[3:], "/")
}

func hasPathSegment(resource, segment string) bool {
	for _, part := range strings.Split(resource, "/") {
		if part == segment {
			return true
		}
	}
	return false
}
