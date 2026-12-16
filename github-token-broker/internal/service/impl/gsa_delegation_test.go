package impl

import (
	"bytes"
	"context"
	"encoding/json"
	"encoding/pem"
	"errors"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/authn"
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/config"
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/githubapp"
	tokenserver "github.com/PingCAP-QE/ee-apps/github-token-broker/internal/service/gen/http/token/server"
	tokenapi "github.com/PingCAP-QE/ee-apps/github-token-broker/internal/service/gen/token"
	goahttp "goa.design/goa/v3/http"
)

func delegatedConfig(t *testing.T, setting string, handler http.HandlerFunc) (*config.Config, *atomic.Int32) {
	t.Helper()
	calls := &atomic.Int32{}
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		if r.URL.Path != "/v1/source-credential" || r.Method != http.MethodPost ||
			r.Header.Get("Authorization") != "Bearer relay-proof" || r.Header.Get("X-GSA-Caller-Token") != "caller-proof" {
			t.Error("delegation lost the target endpoint or identity proofs")
		}
		var body struct{ Repo string }
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil || body.Repo != "example-org/example-repo" {
			t.Errorf("delegation target=%q, decode error=%v", body.Repo, err)
		}
		handler(w, r)
	}))
	t.Cleanup(server.Close)
	dir := t.TempDir()
	ca, relay := filepath.Join(dir, "ca.pem"), filepath.Join(dir, "relay-token")
	if err := os.WriteFile(ca, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: server.Certificate().Raw}), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(relay, []byte("relay-proof"), 0o600); err != nil {
		t.Fatal(err)
	}
	content := "github: {app_id: 1, private_key_path: /not-opened.pem}\nauth:\n  token_file: " + relay +
		"\ngsa:\n  url: " + server.URL + "\n  ca_file: " + ca + "\n  " + setting + `
policy:
  rules:
    - caller: {namespace: ci, service_account: checkout}
      allow:
        - owner: example-org
          repositories: [example-repo, another-repo]
          max_permissions: {contents: write, pull_requests: read}
`
	path := filepath.Join(dir, "config.yaml")
	if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
		t.Fatal(err)
	}
	cfg, err := config.Load(path)
	if err != nil {
		t.Fatal(err)
	}
	return cfg, calls
}

func TestGSADelegationRequiresExplicitRepositoryMatch(t *testing.T) {
	for _, tc := range []struct {
		name, setting string
		matched       bool
		noURL         bool
	}{
		{name: "URL alone"},
		{name: "empty patterns", setting: "repository_patterns: []"},
		{name: "patterns without URL", setting: "repository_patterns: ['example-org/example-*']", noURL: true},
		{name: "different repository", setting: "repository_patterns: ['example-org/tidb-gsa-*']"},
		{name: "different owner", setting: "repository_patterns: ['another-org/*']"},
		{name: "prefix", setting: "repository_patterns: ['example-org/example-*']", matched: true},
		{name: "infix", setting: "repository_patterns: ['example-org/*-repo*']", matched: true},
		{name: "case insensitive", setting: "repository_patterns: ['EXAMPLE-ORG/EXAMPLE-*']", matched: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cfg, calls := delegatedConfig(t, tc.setting, func(w http.ResponseWriter, _ *http.Request) {
				_, _ = w.Write([]byte(`{"source":"gsa","token":"synthetic-source-credential"}`))
			})
			if tc.noURL {
				cfg.GSA.URL = ""
			}
			minter := &fakeMinter{err: githubapp.ErrNoInstallation}
			svc := newService(cfg, minter, nil)
			var audit bytes.Buffer
			svc.logger = slog.New(slog.NewJSONHandler(&audit, nil))
			ctx := authn.WithCallerToken(callerContext(), "caller-proof")
			for range 2 {
				result, err := svc.Issue(ctx, &tokenapi.TokenPayload{Repo: "example-org/example-repo"})
				if !tc.matched {
					if result != nil || serviceError(t, err).Name != "forbidden" || calls.Load() != 0 {
						t.Fatalf("unmatched repository delegated: result=%#v error=%v calls=%d", result, err, calls.Load())
					}
					continue
				}
				if err != nil || result.Source != "gsa" || result.Token != "synthetic-source-credential" || result.ExpiresAt != nil || result.InstallationID != nil {
					t.Fatalf("GSA authorization was not returned: %#v, %v", result, err)
				}
			}
			if tc.matched && (calls.Load() != 2 || minter.calls != 2) {
				t.Fatalf("GSA response was cached: delegate=%d mint=%d", calls.Load(), minter.calls)
			}
			if tc.matched && !strings.Contains(audit.String(), `"source":"gsa"`) {
				t.Fatal("GSA issuance has no source audit")
			}
			if strings.Contains(audit.String(), "synthetic-source-credential") || strings.Contains(audit.String(), "caller-proof") {
				t.Fatal("GSA audit exposed credentials")
			}
		})
	}
}

func TestGSADelegationChecksReloadedPatterns(t *testing.T) {
	cfg, calls := delegatedConfig(t, "repository_patterns: ['example-org/example-*']", func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte(`{"source":"gsa","token":"synthetic-source-credential"}`))
	})
	path := filepath.Join(filepath.Dir(cfg.Auth.TokenFile), "config.yaml")
	store, err := config.NewStore(path, nil)
	if err != nil {
		t.Fatal(err)
	}
	svc := newService(store.Current(), &fakeMinter{err: githubapp.ErrNoInstallation}, nil)
	svc.config = store
	ctx := authn.WithCallerToken(callerContext(), "caller-proof")
	payload := &tokenapi.TokenPayload{Repo: "example-org/example-repo"}
	if result, err := svc.Issue(ctx, payload); err != nil || result.Source != "gsa" {
		t.Fatalf("initial GSA authorization failed: %#v, %v", result, err)
	}
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	data = bytes.Replace(data, []byte("repository_patterns: ['example-org/example-*']"), []byte("repository_patterns: []"), 1)
	if err := os.WriteFile(path, data, 0o600); err != nil {
		t.Fatal(err)
	}
	if err := store.Reload(); err != nil {
		t.Fatal(err)
	}
	if result, err := svc.Issue(ctx, payload); result != nil || serviceError(t, err).Name != "forbidden" {
		t.Fatalf("removed pattern still delegated: %#v, %v", result, err)
	}
	if calls.Load() != 1 {
		t.Fatalf("reused a cached GSA authorization after pattern removal: %d", calls.Load())
	}
}

func TestGSADelegationCannotBypassAppOrScopeChecks(t *testing.T) {
	for _, tc := range []struct {
		name    string
		payload tokenapi.TokenPayload
		mintErr error
	}{
		{name: "App covered", payload: tokenapi.TokenPayload{Repo: "example-org/example-repo"}},
		{name: "upstream error", payload: tokenapi.TokenPayload{Repo: "example-org/example-repo"}, mintErr: errors.New("upstream failed")},
		{name: "timeout", payload: tokenapi.TokenPayload{Repo: "example-org/example-repo"}, mintErr: context.DeadlineExceeded},
		{name: "policy denial", payload: tokenapi.TokenPayload{Repo: "example-org/denied"}, mintErr: githubapp.ErrNoInstallation},
		{name: "write", payload: tokenapi.TokenPayload{Repo: "example-org/example-repo", Permissions: map[string]string{"contents": "write"}}, mintErr: githubapp.ErrNoInstallation},
		{name: "multiple repositories", payload: tokenapi.TokenPayload{Repo: "example-org/example-repo", Repositories: []string{"example-repo", "another-repo"}}, mintErr: githubapp.ErrNoInstallation},
		{name: "other permission", payload: tokenapi.TokenPayload{Repo: "example-org/example-repo", Permissions: map[string]string{"pull_requests": "read"}}, mintErr: githubapp.ErrNoInstallation},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cfg, calls := delegatedConfig(t, "repository_patterns: ['example-org/*']", func(http.ResponseWriter, *http.Request) {
				t.Error("request bypassed App or scope checks")
			})
			minter := &fakeMinter{err: tc.mintErr, token: githubapp.Token{Value: "synthetic-app"}}
			svc := newService(cfg, minter, nil)
			result, err := svc.Issue(authn.WithCallerToken(callerContext(), "caller-proof"), &tc.payload)
			if tc.name == "App covered" {
				if err != nil || result.Source != "app" {
					t.Fatalf("normal App issuance changed: %#v, %v", result, err)
				}
			} else if result != nil || serviceError(t, err).Name != "forbidden" {
				t.Fatalf("request was not refused: %#v, %v", result, err)
			}
			if calls.Load() != 0 || (tc.name == "policy denial" && minter.calls != 0) {
				t.Fatalf("denied request reached GSA or GitHub: GSA=%d mint=%d", calls.Load(), minter.calls)
			}
		})
	}
}

func TestGSADelegationDenialAndOutageAreTerminal(t *testing.T) {
	for _, status := range []int{http.StatusForbidden, http.StatusServiceUnavailable} {
		cfg, calls := delegatedConfig(t, "repository_patterns: ['example-org/example-*']", func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(status)
			_, _ = w.Write([]byte("synthetic-sensitive-upstream-detail"))
		})
		svc := newService(cfg, &fakeMinter{err: githubapp.ErrNoInstallation}, nil)
		result, err := svc.Issue(authn.WithCallerToken(callerContext(), "caller-proof"), &tokenapi.TokenPayload{Repo: "example-org/example-repo"})
		wantName := "forbidden"
		if status == http.StatusServiceUnavailable {
			wantName = "gsa_unavailable"
		}
		if result != nil || serviceError(t, err).Name != wantName || calls.Load() != 1 {
			t.Fatalf("GSA failure not propagated: result=%#v err=%v calls=%d", result, err, calls.Load())
		}
		response := httptest.NewRecorder()
		if err := tokenserver.EncodeIssueError(goahttp.ResponseEncoder, nil)(context.Background(), response, err); err != nil {
			t.Fatal(err)
		}
		if response.Code != status || response.Header().Get("goa-error") != wantName || strings.Contains(response.Body.String(), "synthetic-sensitive-upstream-detail") {
			t.Fatalf("GSA failure lost its terminal discriminator or leaked details: %d %s", response.Code, response.Body.String())
		}
	}
}

func TestGSAAuthorityWithoutAppGrantRechecksEachHTTPExchange(t *testing.T) {
	var allowed atomic.Bool
	allowed.Store(true)
	cfg, calls := delegatedConfig(t, "repository_patterns: ['*/*']", func(w http.ResponseWriter, _ *http.Request) {
		if !allowed.Load() {
			w.WriteHeader(http.StatusForbidden)
			return
		}
		_, _ = w.Write([]byte(`{"source":"gsa","token":"synthetic-source-credential"}`))
	})
	// This repository is registered only with GSA, with no App-policy grant.
	cfg.EffectivePolicy().Rules[0].Allow[0].Repositories = []string{"another-repo"}
	minter := &fakeMinter{lookupErr: githubapp.ErrNoInstallation}
	svc := newService(cfg, minter, nil)
	ctx := authn.WithCallerToken(callerContext(), "caller-proof")
	payload := &tokenapi.TokenPayload{Repo: "example-org/example-repo"}
	if result, err := svc.Issue(ctx, payload); err != nil || result.Source != "gsa" {
		t.Fatalf("GSA authority was blocked by App policy: %#v, %v", result, err)
	}
	allowed.Store(false)
	if result, err := svc.Issue(ctx, payload); result != nil || serviceError(t, err).Name != "forbidden" {
		t.Fatalf("GSA revocation did not take effect: %#v, %v", result, err)
	}
	if calls.Load() != 2 || minter.lookupCalls != 2 || minter.calls != 0 {
		t.Fatalf("wrong routing/caching: delegate=%d lookup=%d mint=%d", calls.Load(), minter.lookupCalls, minter.calls)
	}
}
