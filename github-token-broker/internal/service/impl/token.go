package impl

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"sort"
	"strings"
	"time"

	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/authn"
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/authz"
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/cache"
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/config"
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/githubapp"
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/gsadelegate"
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/metrics"
	tokenapi "github.com/PingCAP-QE/ee-apps/github-token-broker/internal/service/gen/token"
)

// Token implements the generated token service.
type Token struct {
	config    config.Provider
	minter    githubapp.Minter
	cache     *cache.Cache
	metrics   *metrics.Metrics
	logger    *slog.Logger
	readiness func(context.Context) error
	now       func() time.Time
	delegate  gsadelegate.Delegator
}

// TokenOptions are the dependencies of the token service.
type TokenOptions struct {
	Config    config.Provider
	Minter    githubapp.Minter
	Cache     *cache.Cache
	Metrics   *metrics.Metrics
	Logger    *slog.Logger
	Readiness func(context.Context) error
	Now       func() time.Time
	Delegate  gsadelegate.Delegator
}

// NewToken creates the token service implementation.
func NewToken(opts TokenOptions) *Token {
	if opts.Delegate == nil {
		opts.Delegate = gsadelegate.Client{}
	}
	logger := opts.Logger
	if logger == nil {
		logger = slog.Default()
	}
	now := opts.Now
	if now == nil {
		now = time.Now
	}
	return &Token{
		config:    opts.Config,
		minter:    opts.Minter,
		cache:     opts.Cache,
		metrics:   opts.Metrics,
		logger:    logger,
		readiness: opts.Readiness,
		now:       now,
		delegate:  opts.Delegate,
	}
}

// Issue implements the token issue method.
func (s *Token) Issue(ctx context.Context, payload *tokenapi.TokenPayload) (*tokenapi.TokenResult, error) {
	cfg := s.config.Current()
	if cfg == nil {
		return nil, tokenapi.MakeNotReady(errors.New("configuration is not loaded"))
	}
	caller, ok := authn.CallerFromContext(ctx)
	if !ok {
		return nil, tokenapi.MakeUnauthorized(errors.New("caller is not authenticated"))
	}
	owner, repository, err := splitRepo(payload.Repo)
	if err != nil {
		return nil, tokenapi.MakeBadRequest(err)
	}
	if err := validateNarrowing(payload.Repositories, repository); err != nil {
		return nil, tokenapi.MakeBadRequest(err)
	}
	repositories := normalizeRepositories(payload.Repositories)
	if len(repositories) == 0 {
		// Never request an installation-wide token, including for reads.
		repositories = []string{repository}
	}

	permissions, err := cfg.EffectivePolicy().Authorize(caller, owner, repository, repositories, payload.Permissions)
	if err != nil {
		if errors.Is(err, authz.ErrCallerNotAllowed) ||
			errors.Is(err, authz.ErrRepositoryNotAllowed) ||
			errors.Is(err, authz.ErrPermissionNotAllowed) {
			// App grants do not authorize GSA sources. Discover coverage
			// without minting an unauthorized App token; after a definitive
			// miss, GSA independently checks the caller and registration.
			requested := authz.NormalizePermissions(payload.Permissions)
			if canDelegateGSA(cfg.GSA, owner, repository, repositories, requested) {
				_, discoveryErr := s.minter.FindInstallation(ctx, owner, repository)
				if errors.Is(discoveryErr, githubapp.ErrNoInstallation) {
					return s.issueGSA(ctx, cfg, caller, owner, repository, repositories, requested)
				}
				if discoveryErr != nil {
					return nil, s.appFailure(caller, owner, repository, discoveryErr)
				}
			}
			return nil, tokenapi.MakeForbidden(err)
		}
		return nil, tokenapi.MakeBadRequest(err)
	}

	s.cache.SetTTLMargin(cfg.Cache.TTLMargin)

	key := cacheKey(owner, repository, repositories, permissions)
	token, err := s.cache.GetOrMint(ctx, key, func(ctx context.Context) (cache.Token, error) {
		start := time.Now()
		minted, err := s.minter.Mint(ctx, owner, repository, repositories, permissions)
		s.metrics.MintDuration(time.Since(start))
		if err != nil {
			// Only App tokens belong in this cache. GSA authorizes each
			// eligible request independently after an installation miss.
			return cache.Token{}, err
		}
		return cache.Token{
			Value:          minted.Value,
			ExpiresAt:      minted.ExpiresAt,
			InstallationID: minted.InstallationID,
			Source:         "app",
		}, nil
	})
	if err != nil {
		if errors.Is(err, githubapp.ErrNoInstallation) && canDelegateGSA(cfg.GSA, owner, repository, repositories, permissions) {
			return s.issueGSA(ctx, cfg, caller, owner, repository, repositories, permissions)
		}
		return nil, s.appFailure(caller, owner, repository, err)
	}

	s.metrics.Request(token.Source, true)
	s.auditIssue(caller, owner, repository, repositories, permissions, token.Source)

	result := &tokenapi.TokenResult{
		Token:  token.Value,
		Source: token.Source,
	}
	if !token.ExpiresAt.IsZero() {
		expiresAt := token.ExpiresAt.UTC().Format(time.RFC3339)
		result.ExpiresAt = &expiresAt
	}
	if token.InstallationID != 0 {
		installationID := token.InstallationID
		result.InstallationID = &installationID
	}
	return result, nil
}

func canDelegateGSA(cfg config.GSA, owner, repository string, repositories []string, permissions map[string]string) bool {
	return cfg.URL != "" && cfg.MatchesRepository(owner+"/"+repository) &&
		len(repositories) == 1 && strings.EqualFold(repositories[0], repository) &&
		len(permissions) == 1 && permissions["contents"] == "read"
}

func (s *Token) issueGSA(ctx context.Context, cfg *config.Config, caller authz.Caller, owner, repository string, repositories []string, permissions map[string]string) (*tokenapi.TokenResult, error) {
	value, err := s.delegate.Exchange(ctx, cfg.GSA, cfg.Auth.TokenFile, authn.CallerTokenFromContext(ctx), owner+"/"+repository)
	if errors.Is(err, gsadelegate.ErrDenied) {
		return nil, tokenapi.MakeForbidden(gsadelegate.ErrDenied)
	}
	if err != nil {
		return nil, tokenapi.MakeGsaUnavailable(gsadelegate.ErrUnavailable)
	}
	s.metrics.Request("gsa", true)
	s.auditIssue(caller, owner, repository, repositories, permissions, "gsa")
	// GSA owns authorization and source credentials. Do not claim App-style
	// scope/expiry or put this original source PAT in the App token cache.
	return &tokenapi.TokenResult{Token: value, Source: "gsa"}, nil
}

func (s *Token) appFailure(caller authz.Caller, owner, repository string, err error) error {
	reason := "upstream"
	switch {
	case errors.Is(err, githubapp.ErrNoInstallation):
		reason = "no_installation"
	case errors.Is(err, context.DeadlineExceeded):
		reason = "timeout"
	case errors.Is(err, context.Canceled):
		reason = "canceled"
	}
	s.logger.Warn("repository-scoped App authorization failed",
		"namespace", caller.Namespace, "service_account", caller.ServiceAccount,
		"owner", owner, "repository", repository, "reason", reason)
	// Existing HTTP clients treat 403 as terminal; 404/5xx may use a PAT.
	return tokenapi.MakeForbidden(errors.New("repository-scoped App authorization is unavailable"))
}

func (s *Token) auditIssue(caller authz.Caller, owner, repository string, repositories []string, permissions map[string]string, source string) {
	s.logger.Info("issued github token",
		"namespace", caller.Namespace,
		"service_account", caller.ServiceAccount,
		"owner", owner,
		"repository", repository,
		"repositories", repositories,
		"permissions", permissions,
		"source", source,
	)
}

// Healthz implements the liveness check.
func (s *Token) Healthz(context.Context) (string, error) {
	return "ok", nil
}

// Readyz implements the readiness check.
func (s *Token) Readyz(ctx context.Context) (string, error) {
	if s.config == nil || s.config.Current() == nil {
		return "", tokenapi.MakeNotReady(errors.New("configuration is not loaded"))
	}
	if s.readiness != nil {
		if err := s.readiness(ctx); err != nil {
			return "", tokenapi.MakeNotReady(err)
		}
	}
	return "ready", nil
}

func splitRepo(repo string) (string, string, error) {
	parts := strings.Split(repo, "/")
	if len(parts) != 2 || strings.TrimSpace(parts[0]) == "" || strings.TrimSpace(parts[1]) == "" {
		return "", "", errors.New("repo must be owner/name")
	}
	return strings.TrimSpace(parts[0]), strings.TrimSpace(parts[1]), nil
}

func validateNarrowing(repositories []string, repository string) error {
	if len(repositories) == 0 {
		return nil
	}
	found := false
	for _, name := range repositories {
		name = strings.TrimSpace(name)
		if name == "" || strings.Contains(name, "/") {
			return errors.New("repositories must be repository names")
		}
		if strings.EqualFold(name, repository) {
			found = true
		}
	}
	if !found {
		return fmt.Errorf("repositories must include the target repository %q", repository)
	}
	return nil
}

func normalizeRepositories(repositories []string) []string {
	seen := map[string]struct{}{}
	out := make([]string, 0, len(repositories))
	for _, name := range repositories {
		name = strings.TrimSpace(name)
		if name == "" {
			continue
		}
		key := strings.ToLower(name)
		if _, ok := seen[key]; ok {
			continue
		}
		seen[key] = struct{}{}
		out = append(out, name)
	}
	sort.Strings(out)
	return out
}

func cacheKey(owner, repository string, repositories []string, permissions map[string]string) string {
	permKeys := make([]string, 0, len(permissions))
	for name, level := range permissions {
		permKeys = append(permKeys, name+"="+level)
	}
	sort.Strings(permKeys)
	return strings.ToLower(owner) + "|" + strings.ToLower(repository) + "|" + strings.Join(repositories, ",") + "|" + strings.Join(permKeys, ",")
}
