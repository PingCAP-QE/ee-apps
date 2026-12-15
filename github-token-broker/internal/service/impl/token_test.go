package impl

import (
	"context"
	"errors"
	"fmt"
	"maps"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	goa "goa.design/goa/v3/pkg"

	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/authn"
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/authz"
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/cache"
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/config"
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/githubapp"
	tokenserver "github.com/PingCAP-QE/ee-apps/github-token-broker/internal/service/gen/http/token/server"
	tokenapi "github.com/PingCAP-QE/ee-apps/github-token-broker/internal/service/gen/token"
	goahttp "goa.design/goa/v3/http"
)

type fakeMinter struct {
	token githubapp.Token
	err   error
	calls int
	repos []string
	perms map[string]string
}

func (f *fakeMinter) Mint(_ context.Context, _, _ string, repositories []string, permissions map[string]string) (githubapp.Token, error) {
	f.calls++
	f.repos = repositories
	f.perms = permissions
	return f.token, f.err
}

func testConfig(t *testing.T, contentsLevel string) *config.Config {
	t.Helper()
	dir := t.TempDir()
	path := filepath.Join(dir, "config.yaml")
	content := fmt.Sprintf(`
github:
  app_id: 1
  private_key_path: /tmp/key.pem
cache:
  ttl_margin: 1m
  max_entries: 10
policy:
  rules:
    - caller: {namespace: ci, service_account: checkout}
      allow:
        - owner: example-org
          repositories: ["example-repo", "another-repo"]
          max_permissions: {contents: %s}
`, contentsLevel)
	if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
		t.Fatal(err)
	}
	cfg, err := config.Load(path)
	if err != nil {
		t.Fatal(err)
	}
	return cfg
}

func newService(cfg *config.Config, minter githubapp.Minter, readiness func(context.Context) error) *Token {
	return NewToken(TokenOptions{
		Config:    config.StaticProvider{Cfg: cfg},
		Minter:    minter,
		Cache:     cache.New(time.Minute, 10),
		Readiness: readiness,
		Now:       func() time.Time { return time.Unix(1000, 0) },
	})
}

func callerContext() context.Context {
	return authn.WithCaller(context.Background(), authz.Caller{Namespace: "ci", ServiceAccount: "checkout"})
}

func serviceError(t *testing.T, err error) *goa.ServiceError {
	t.Helper()
	var gerr *goa.ServiceError
	if !errors.As(err, &gerr) {
		t.Fatalf("expected a goa.ServiceError, got %v", err)
	}
	return gerr
}

func TestIssueApp(t *testing.T) {
	minter := &fakeMinter{token: githubapp.Token{
		Value:          "ghs_test",
		ExpiresAt:      time.Unix(2000, 0),
		InstallationID: 42,
	}}
	svc := newService(testConfig(t, "read"), minter, nil)

	result, err := svc.Issue(callerContext(), &tokenapi.TokenPayload{Repo: "example-org/example-repo"})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if result.Token != "ghs_test" || result.Source != "app" {
		t.Fatalf("unexpected result: %#v", result)
	}
	if result.ExpiresAt == nil || *result.ExpiresAt != "1970-01-01T00:33:20Z" {
		t.Fatalf("unexpected expiry: %#v", result.ExpiresAt)
	}
	if result.InstallationID == nil || *result.InstallationID != 42 {
		t.Fatalf("unexpected installation id: %#v", result.InstallationID)
	}
	if len(minter.repos) != 0 {
		t.Fatalf("expected an installation-wide read token, got %#v", minter.repos)
	}
	if minter.perms["contents"] != "read" {
		t.Fatalf("unexpected permissions: %#v", minter.perms)
	}
}

func TestIssueWriteNarrowsRepository(t *testing.T) {
	minter := &fakeMinter{token: githubapp.Token{Value: "ghs_write", ExpiresAt: time.Unix(2000, 0), InstallationID: 42}}
	svc := newService(testConfig(t, "write"), minter, nil)

	_, err := svc.Issue(callerContext(), &tokenapi.TokenPayload{
		Repo:        "example-org/example-repo",
		Permissions: map[string]string{"contents": "write"},
	})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if len(minter.repos) != 1 || minter.repos[0] != "example-repo" {
		t.Fatalf("write token must be narrowed, got %#v", minter.repos)
	}
}

func TestIssueForbidden(t *testing.T) {
	svc := newService(testConfig(t, "read"), &fakeMinter{}, nil)
	_, err := svc.Issue(callerContext(), &tokenapi.TokenPayload{Repo: "example-org/not-allowed"})
	if gerr := serviceError(t, err); gerr.Name != "forbidden" {
		t.Fatalf("unexpected error name: %s", gerr.Name)
	}
}

func TestIssueBadRequest(t *testing.T) {
	svc := newService(testConfig(t, "read"), &fakeMinter{}, nil)
	_, err := svc.Issue(callerContext(), &tokenapi.TokenPayload{Repo: "invalid"})
	if gerr := serviceError(t, err); gerr.Name != "bad_request" {
		t.Fatalf("unexpected error name: %s", gerr.Name)
	}
}

func TestIssueUnauthorized(t *testing.T) {
	svc := newService(testConfig(t, "read"), &fakeMinter{}, nil)
	_, err := svc.Issue(context.Background(), &tokenapi.TokenPayload{Repo: "example-org/example-repo"})
	if gerr := serviceError(t, err); gerr.Name != "unauthorized" {
		t.Fatalf("unexpected error name: %s", gerr.Name)
	}
}

func TestIssueNoInstallation(t *testing.T) {
	svc := newService(testConfig(t, "read"), &fakeMinter{err: githubapp.ErrNoInstallation}, nil)
	_, err := svc.Issue(callerContext(), &tokenapi.TokenPayload{Repo: "example-org/example-repo"})
	if gerr := serviceError(t, err); gerr.Name != "not_found" {
		t.Fatalf("unexpected error name: %s", gerr.Name)
	}
}

func TestIssueUpstream(t *testing.T) {
	svc := newService(testConfig(t, "read"), &fakeMinter{err: errors.New("boom")}, nil)
	_, err := svc.Issue(callerContext(), &tokenapi.TokenPayload{Repo: "example-org/example-repo"})
	if gerr := serviceError(t, err); gerr.Name != "upstream" {
		t.Fatalf("unexpected error name: %s", gerr.Name)
	}
}

func TestIssueBadNarrowing(t *testing.T) {
	svc := newService(testConfig(t, "read"), &fakeMinter{}, nil)
	_, err := svc.Issue(callerContext(), &tokenapi.TokenPayload{
		Repo:         "example-org/example-repo",
		Repositories: []string{"another-repo"},
	})
	if gerr := serviceError(t, err); gerr.Name != "bad_request" {
		t.Fatalf("unexpected error name: %s", gerr.Name)
	}
}

func TestIssueTimeout(t *testing.T) {
	svc := newService(testConfig(t, "read"), &fakeMinter{err: context.DeadlineExceeded}, nil)
	_, err := svc.Issue(callerContext(), &tokenapi.TokenPayload{Repo: "example-org/example-repo"})
	if gerr := serviceError(t, err); gerr.Name != "timeout" {
		t.Fatalf("unexpected error name: %s", gerr.Name)
	}
}

func TestIssueCacheHit(t *testing.T) {
	minter := &fakeMinter{token: githubapp.Token{Value: "ghs_cached", ExpiresAt: time.Now().Add(time.Hour), InstallationID: 42}}
	svc := newService(testConfig(t, "read"), minter, nil)
	payload := &tokenapi.TokenPayload{Repo: "example-org/example-repo"}
	for i := 0; i < 2; i++ {
		if _, err := svc.Issue(callerContext(), payload); err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
	}
	if minter.calls != 1 {
		t.Fatalf("expected one mint, got %d", minter.calls)
	}
}

func TestHealth(t *testing.T) {
	svc := newService(testConfig(t, "read"), &fakeMinter{}, nil)
	if value, err := svc.Healthz(context.Background()); err != nil || value != "ok" {
		t.Fatalf("unexpected healthz result: %q %v", value, err)
	}
	if value, err := svc.Readyz(context.Background()); err != nil || value != "ready" {
		t.Fatalf("unexpected readyz result: %q %v", value, err)
	}
}

func TestReadyzFailure(t *testing.T) {
	svc := newService(testConfig(t, "read"), &fakeMinter{}, func(context.Context) error {
		return errors.New("kubernetes unavailable")
	})
	_, err := svc.Readyz(context.Background())
	if gerr := serviceError(t, err); gerr.Name != "not_ready" {
		t.Fatalf("unexpected error name: %s", gerr.Name)
	}
}

func TestNormalizeRepositories(t *testing.T) {
	got := normalizeRepositories([]string{" b ", "a", "B", "a", ""})
	if len(got) != 2 || got[0] != "a" || got[1] != "b" {
		t.Fatalf("unexpected repositories: %#v", got)
	}
}

func TestIssueRestrictedRepositoryScope(t *testing.T) {
	path := filepath.Join(t.TempDir(), "config.yaml")
	if err := os.WriteFile(path, []byte(`
github: {app_id: 1, private_key_path: /not-opened/key.pem}
gsa: {url: https://gsa.example.com}
policy:
  rules:
    - caller: {namespace: ci, service_account: checkout}
      allow:
        - owner: example-org
          repositories: [example-repo, another-repo]
          max_permissions: {contents: write}
          restrict_to_repository: true
`), 0o600); err != nil {
		t.Fatal(err)
	}
	cfg, err := config.Load(path)
	if err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		name, level string
		repos       []string
	}{
		{name: "default read"},
		{name: "empty list", repos: []string{}},
		{name: "normalized write", level: "WRITE"},
		{name: "explicit target", repos: []string{"example-repo"}},
		{name: "case insensitive duplicates", repos: []string{"EXAMPLE-REPO", "example-repo"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			minter := &fakeMinter{token: githubapp.Token{Value: "synthetic-app"}}
			svc := newService(cfg, minter, nil)
			delegate := &fakeDelegate{}
			svc.delegate = delegate
			payload := &tokenapi.TokenPayload{Repo: "example-org/example-repo", Repositories: tc.repos}
			level := "read"
			if tc.level != "" {
				payload.Permissions = map[string]string{" Contents ": tc.level}
				level = strings.ToLower(tc.level)
			}
			result, err := svc.Issue(callerContext(), payload)
			if err != nil || result.Source != "app" || minter.calls != 1 || delegate.calls != 0 ||
				!slices.Equal(minter.repos, []string{"example-repo"}) || !maps.Equal(minter.perms, map[string]string{"contents": level}) {
				t.Fatalf("Issue=%#v, %v; mint=%d repos=%v perms=%v delegate=%d", result, err, minter.calls, minter.repos, minter.perms, delegate.calls)
			}
		})
	}
}

func TestIssueRestrictedMintFailures(t *testing.T) {
	for _, mintErr := range []error{
		githubapp.ErrNoInstallation,
		fmt.Errorf("discovery: %w", githubapp.ErrNoInstallation),
		errors.New("synthetic-sensitive-upstream-detail"),
		context.DeadlineExceeded,
		context.Canceled,
	} {
		t.Run(mintErr.Error(), func(t *testing.T) {
			cfg := testConfig(t, "read")
			cfg.EffectivePolicy().Rules[0].Allow[0].RestrictToRepository = true
			cfg.GSA.URL = "https://gsa.example.com"
			minter := &fakeMinter{err: mintErr}
			svc := newService(cfg, minter, nil)
			delegate := &fakeDelegate{}
			svc.delegate = delegate
			_, err := svc.Issue(callerContext(), &tokenapi.TokenPayload{Repo: "example-org/example-repo"})
			gerr := serviceError(t, err)
			if gerr.Name != "forbidden" || gerr.Message != "repository-restricted App authorization is unavailable" {
				t.Fatalf("restricted error = %#v", gerr)
			}
			response := httptest.NewRecorder()
			if err := tokenserver.EncodeIssueError(goahttp.ResponseEncoder, nil)(context.Background(), response, err); err != nil {
				t.Fatal(err)
			}
			if response.Code != 403 || response.Header().Get("goa-error") != "forbidden" || minter.calls != 1 || delegate.calls != 0 {
				t.Fatalf("wire denial = %d %s; mint=%d delegate=%d", response.Code, response.Body.String(), minter.calls, delegate.calls)
			}
		})
	}
}

func TestIssueRepositoryRestrictionReloadCache(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "config.yaml")
	if err := os.WriteFile(path, []byte(`
github: {app_id: 1, private_key_path: /not-opened/key.pem}
policy: {file: policy.yaml}
`), 0o600); err != nil {
		t.Fatal(err)
	}
	update := func(setting string) {
		t.Helper()
		policy := fmt.Sprintf(`
rules:
  - caller: {namespace: ci, service_account: checkout}
    allow:
      - owner: example-org
        repositories: [example-repo, another-repo]
        max_permissions: {contents: read}
        restrict_to_repository: %s
`, setting)
		if err := os.WriteFile(filepath.Join(dir, "policy.yaml"), []byte(policy), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	update("false")
	store, err := config.NewStore(path, nil)
	if err != nil {
		t.Fatal(err)
	}
	minter := &fakeMinter{token: githubapp.Token{Value: "synthetic-wide", ExpiresAt: time.Now().Add(time.Hour)}}
	svc := newService(store.Current(), minter, nil)
	svc.config = store
	issue := func(repos []string, want string) {
		t.Helper()
		result, err := svc.Issue(callerContext(), &tokenapi.TokenPayload{Repo: "example-org/example-repo", Repositories: repos})
		if err != nil || result.Token != want {
			t.Fatalf("Issue = %#v, %v, want %s", result, err, want)
		}
	}
	issue(nil, "synthetic-wide")
	if len(minter.repos) != 0 {
		t.Fatalf("false narrowed read scope: %v", minter.repos)
	}
	issue([]string{"example-repo", "another-repo"}, "synthetic-wide")
	if minter.calls != 2 || !slices.Equal(minter.repos, []string{"another-repo", "example-repo"}) {
		t.Fatalf("wide mint=%d repos=%v", minter.calls, minter.repos)
	}
	update("true")
	if err := store.Reload(); err != nil {
		t.Fatal(err)
	}
	minter.token.Value = "synthetic-narrow"
	issue(nil, "synthetic-narrow")
	issue([]string{"example-repo"}, "synthetic-narrow")
	if minter.calls != 3 || !slices.Equal(minter.repos, []string{"example-repo"}) {
		t.Fatalf("narrow mint=%d repos=%v", minter.calls, minter.repos)
	}
	_, err = svc.Issue(callerContext(), &tokenapi.TokenPayload{Repo: "example-org/example-repo", Repositories: []string{"example-repo", "another-repo"}})
	if serviceError(t, err).Name != "forbidden" {
		t.Fatalf("expanded cached request = %v", err)
	}
	update("false")
	if err := store.Reload(); err != nil {
		t.Fatal(err)
	}
	issue(nil, "synthetic-wide")
	if minter.calls != 3 {
		t.Fatalf("unexpected mint after reload: %d", minter.calls)
	}
}
