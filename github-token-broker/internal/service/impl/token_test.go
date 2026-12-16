package impl

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"testing"
	"time"

	goa "goa.design/goa/v3/pkg"

	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/authn"
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/authz"
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/cache"
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/config"
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/githubapp"
	tokenapi "github.com/PingCAP-QE/ee-apps/github-token-broker/internal/service/gen/token"
)

type fakeMinter struct {
	lookupErr   error
	lookupCalls int
	token       githubapp.Token
	err         error
	calls       int
	repos       []string
	perms       map[string]string
}

func (f *fakeMinter) FindInstallation(context.Context, string, string) (int64, error) {
	f.lookupCalls++
	return 42, f.lookupErr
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
	if !slices.Equal(minter.repos, []string{"example-repo"}) {
		t.Fatalf("read token must be narrowed to the target, got %#v", minter.repos)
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

func TestIssueRepositoryScope(t *testing.T) {
	for _, tc := range []struct {
		name    string
		allowed []string
		repos   []string
		want    []string
	}{
		{name: "omitted request", allowed: []string{"example-repo", "another-repo"}, want: []string{"example-repo"}},
		{name: "empty request", allowed: []string{"example-repo", "another-repo"}, repos: []string{}, want: []string{"example-repo"}},
		{name: "wildcard target", allowed: []string{"*"}, want: []string{"example-repo"}},
		{name: "prefix target", allowed: []string{"example-*"}, want: []string{"example-repo"}},
		{name: "infix target", allowed: []string{"*-repo*"}, want: []string{"example-repo"}},
		{name: "explicit authorized repositories", allowed: []string{"example-repo", "another-repo"}, repos: []string{"example-repo", "another-repo"}, want: []string{"another-repo", "example-repo"}},
		{name: "normalized target", allowed: []string{"example-repo"}, repos: []string{" EXAMPLE-REPO ", "example-repo"}, want: []string{"EXAMPLE-REPO"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cfg := testConfig(t, "read")
			cfg.EffectivePolicy().Rules[0].Allow[0].Repositories = tc.allowed
			minter := &fakeMinter{token: githubapp.Token{Value: "synthetic-app"}}
			svc := newService(cfg, minter, nil)
			_, err := svc.Issue(callerContext(), &tokenapi.TokenPayload{Repo: "example-org/example-repo", Repositories: tc.repos})
			if err != nil {
				t.Fatal(err)
			}
			if minter.calls != 1 || !slices.Equal(minter.repos, tc.want) {
				t.Fatalf("mint calls=%d repositories=%v, want %v", minter.calls, minter.repos, tc.want)
			}
		})
	}
}

func TestIssueCannotReuseInstallationWideCache(t *testing.T) {
	minter := &fakeMinter{token: githubapp.Token{Value: "synthetic-single", ExpiresAt: time.Now().Add(time.Hour)}}
	svc := newService(testConfig(t, "read"), minter, nil)
	wideKey := cacheKey("example-org", "example-repo", nil, map[string]string{"contents": "read"})
	_, err := svc.cache.GetOrMint(callerContext(), wideKey, func(context.Context) (cache.Token, error) {
		return cache.Token{Value: "synthetic-wide", ExpiresAt: time.Now().Add(time.Hour), Source: "app"}, nil
	})
	if err != nil {
		t.Fatal(err)
	}
	for _, repos := range [][]string{nil, {}, {"example-repo"}} {
		result, err := svc.Issue(callerContext(), &tokenapi.TokenPayload{Repo: "example-org/example-repo", Repositories: repos})
		if err != nil {
			t.Fatal(err)
		}
		if result.Token != "synthetic-single" {
			t.Fatalf("received an installation-wide cached token: %q", result.Token)
		}
	}
	if minter.calls != 1 || !slices.Equal(minter.repos, []string{"example-repo"}) {
		t.Fatalf("mint calls=%d repositories=%v", minter.calls, minter.repos)
	}
}

func TestIssuePolicyReloadChecksScopeBeforeCache(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "config.yaml")
	if err := os.WriteFile(path, []byte("github: {app_id: 1, private_key_path: /not-opened.pem}\npolicy: {file: policy.yaml}\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	update := func(repos string) {
		t.Helper()
		policy := fmt.Sprintf(`rules:
  - caller: {namespace: ci, service_account: checkout}
    allow:
      - owner: example-org
        repositories: %s
        max_permissions: {contents: read}
`, repos)
		if err := os.WriteFile(filepath.Join(dir, "policy.yaml"), []byte(policy), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	update(`["example-repo", "another-repo"]`)
	store, err := config.NewStore(path, nil)
	if err != nil {
		t.Fatal(err)
	}
	minter := &fakeMinter{token: githubapp.Token{Value: "synthetic-multiple", ExpiresAt: time.Now().Add(time.Hour)}}
	svc := newService(store.Current(), minter, nil)
	svc.config = store
	payload := &tokenapi.TokenPayload{Repo: "example-org/example-repo", Repositories: []string{"example-repo", "another-repo"}}
	if _, err := svc.Issue(callerContext(), payload); err != nil {
		t.Fatal(err)
	}
	update(`["example-*"]`)
	if err := store.Reload(); err != nil {
		t.Fatal(err)
	}
	if _, err := svc.Issue(callerContext(), payload); serviceError(t, err).Name != "forbidden" {
		t.Fatal("cached multi-repository token bypassed the new pattern grant")
	}
	payload.Repositories = nil
	minter.token.Value = "synthetic-single"
	result, err := svc.Issue(callerContext(), payload)
	if err != nil {
		t.Fatal(err)
	}
	if result.Token != "synthetic-single" || minter.calls != 2 || !slices.Equal(minter.repos, []string{"example-repo"}) {
		t.Fatalf("incorrect scoped token after reload: %#v, mint calls=%d repos=%v", result, minter.calls, minter.repos)
	}
	update(`[]`)
	if err := store.Reload(); err == nil {
		t.Fatal("empty repositories accepted on reload")
	}
	if _, err := svc.Issue(callerContext(), &tokenapi.TokenPayload{Repo: payload.Repo, Repositories: []string{"example-repo", "another-repo"}}); serviceError(t, err).Name != "forbidden" {
		t.Fatal("invalid reload replaced the last valid policy")
	}
	update(`["another-repo"]`)
	if err := store.Reload(); err != nil {
		t.Fatal(err)
	}
	if _, err := svc.Issue(callerContext(), payload); serviceError(t, err).Name != "forbidden" {
		t.Fatal("cached single-repository token bypassed revocation")
	}
	if minter.calls != 2 {
		t.Fatalf("denied requests reached the minter: %d calls", minter.calls)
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
	if gerr := serviceError(t, err); gerr.Name != "forbidden" {
		t.Fatalf("unexpected error name: %s", gerr.Name)
	}
}

func TestIssueUpstream(t *testing.T) {
	svc := newService(testConfig(t, "read"), &fakeMinter{err: errors.New("boom")}, nil)
	_, err := svc.Issue(callerContext(), &tokenapi.TokenPayload{Repo: "example-org/example-repo"})
	if gerr := serviceError(t, err); gerr.Name != "forbidden" {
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
	if gerr := serviceError(t, err); gerr.Name != "forbidden" {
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
