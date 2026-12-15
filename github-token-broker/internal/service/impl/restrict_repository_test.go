package impl

import (
	"context"
	"errors"
	"fmt"
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"

	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/config"
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/githubapp"
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/metrics"
	tokenserver "github.com/PingCAP-QE/ee-apps/github-token-broker/internal/service/gen/http/token/server"
	tokenapi "github.com/PingCAP-QE/ee-apps/github-token-broker/internal/service/gen/token"
	goahttp "goa.design/goa/v3/http"
)

const repositoryGrant = `
        - owner: example-org
          repositories: [example-repo, another-repo]
          restrict_to_repository: true
          max_permissions: {contents: write}
`

func repositoryConfigFile(t *testing.T, grants string, external bool) string {
	t.Helper()
	dir := t.TempDir()
	policy := "rules:\n  - caller: {namespace: ci, service_account: checkout}\n    allow:\n" + grants
	content := "github:\n  app_id: 1\n  private_key_path: /not-opened/key.pem\ngsa:\n  url: https://gsa.example.com\n"
	if external {
		if err := os.WriteFile(filepath.Join(dir, "policy.yaml"), []byte(policy), 0o600); err != nil {
			t.Fatal(err)
		}
		content += "policy:\n  file: policy.yaml\n"
	} else {
		content += "policy:\n  " + strings.ReplaceAll(policy, "\n", "\n  ")
	}
	path := filepath.Join(dir, "config.yaml")
	if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

func TestIssueRestrictedRejectsExpandedScope(t *testing.T) {
	grants := strings.Replace(repositoryGrant, "{contents: write}", "{contents: write, members: read, pull_requests: read}", 1)
	for _, tc := range []struct {
		name  string
		repos []string
		perms map[string]string
	}{
		{name: "additional allowed repository", repos: []string{"example-repo", "another-repo"}},
		{name: "organization permission", perms: map[string]string{"members": "read"}},
		{name: "mixed permissions", perms: map[string]string{"contents": "read", "members": "read"}},
		{name: "other repository permission", perms: map[string]string{"pull_requests": "read"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cfg, err := config.Load(repositoryConfigFile(t, grants, false))
			if err != nil {
				t.Fatal(err)
			}
			minter := &fakeMinter{}
			svc := newService(cfg, minter, nil)
			delegate := &fakeDelegate{}
			svc.delegate = delegate
			_, err = svc.Issue(callerContext(), &tokenapi.TokenPayload{Repo: "example-org/example-repo", Repositories: tc.repos, Permissions: tc.perms})
			if got := serviceError(t, err).Name; got != "forbidden" {
				t.Fatalf("error = %s, want forbidden", got)
			}
			if minter.calls != 0 || delegate.calls != 0 {
				t.Fatal("denied request reached credential provider")
			}
		})
	}
}

func TestIssueRestrictedKeepsValidation(t *testing.T) {
	for _, tc := range []struct {
		name, repo, wantError string
		repos                 []string
		perms                 map[string]string
	}{
		{name: "unlisted target", repo: "example-org/not-allowed", wantError: "forbidden"},
		{name: "other owner", repo: "another-org/example-repo", wantError: "forbidden"},
		{name: "malformed target", repo: "example-org/example-repo/extra", wantError: "bad_request"},
		{name: "missing target in list", repos: []string{"another-repo"}, wantError: "bad_request"},
		{name: "malformed repository name", repos: []string{"example-repo", "owner/another-repo"}, wantError: "bad_request"},
		{name: "invalid permission level", perms: map[string]string{"contents": "admin"}, wantError: "forbidden"},
		{name: "write exceeds grant", perms: map[string]string{"contents": "write"}, wantError: "forbidden"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			grant := strings.Replace(repositoryGrant, "{contents: write}", "{contents: read}", 1)
			cfg, err := config.Load(repositoryConfigFile(t, grant, false))
			if err != nil {
				t.Fatal(err)
			}
			minter := &fakeMinter{}
			svc := newService(cfg, minter, nil)
			delegate := &fakeDelegate{}
			svc.delegate = delegate
			repo := tc.repo
			if repo == "" {
				repo = "example-org/example-repo"
			}
			_, err = svc.Issue(callerContext(), &tokenapi.TokenPayload{Repo: repo, Repositories: tc.repos, Permissions: tc.perms})
			if got := serviceError(t, err).Name; got != tc.wantError {
				t.Fatalf("error = %s, want %s", got, tc.wantError)
			}
			if minter.calls != 0 || delegate.calls != 0 {
				t.Fatal("denied request reached credential provider")
			}
		})
	}
}

func TestIssueRestrictedNeverDelegates(t *testing.T) {
	for _, tc := range []struct {
		name       string
		mintErr    error
		wantReason string
	}{
		{"missing installation", githubapp.ErrNoInstallation, "not_installed"},
		{"wrapped missing installation", fmt.Errorf("discovery: %w", githubapp.ErrNoInstallation), "not_installed"},
		{"mint failure", errors.New("synthetic-sensitive-upstream-detail"), "upstream"},
		{"deadline", context.DeadlineExceeded, "timeout"},
		{"cancelled", context.Canceled, "timeout"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cfg, err := config.Load(repositoryConfigFile(t, repositoryGrant, false))
			if err != nil {
				t.Fatal(err)
			}
			minter := &fakeMinter{err: tc.mintErr}
			svc := newService(cfg, minter, nil)
			brokerMetrics, err := metrics.New()
			if err != nil {
				t.Fatal(err)
			}
			svc.metrics = brokerMetrics
			delegate := &fakeDelegate{}
			svc.delegate = delegate
			for range 2 {
				_, err := svc.Issue(callerContext(), &tokenapi.TokenPayload{Repo: "example-org/example-repo"})
				gerr := serviceError(t, err)
				if gerr.Name != "forbidden" || gerr.Message != "repository-restricted App authorization is unavailable" {
					t.Fatalf("restricted mint error = %#v, want fixed terminal denial", gerr)
				}
				response := httptest.NewRecorder()
				if err := tokenserver.EncodeIssueError(goahttp.ResponseEncoder, nil)(context.Background(), response, err); err != nil {
					t.Fatal(err)
				}
				if response.Code != 403 || response.Header().Get("goa-error") != "forbidden" {
					t.Fatalf("wire denial = %d %s", response.Code, response.Body.String())
				}
			}
			metricResponse := httptest.NewRecorder()
			brokerMetrics.Handler().ServeHTTP(metricResponse, httptest.NewRequest("GET", "/metrics", nil))
			wantReason := `reason="` + tc.wantReason + `"} 2`
			found := false
			for _, line := range strings.Split(metricResponse.Body.String(), "\n") {
				if strings.HasPrefix(line, "github_token_broker_restricted_mint_failures_total{") && strings.Contains(line, wantReason) {
					found = true
				}
			}
			if !found {
				t.Fatalf("missing diagnostic count %s", wantReason)
			}
			if delegate.calls != 0 || minter.calls != 2 || !reflect.DeepEqual(minter.repos, []string{"example-repo"}) {
				t.Fatalf("credential calls: mint=%d repos=%v delegate=%d", minter.calls, minter.repos, delegate.calls)
			}
		})
	}
}

func TestIssueRestrictedRepository(t *testing.T) {
	for _, external := range []bool{false, true} {
		for _, tc := range []struct {
			name, setting, target, level string
			repos, wantRepos             []string
		}{
			{name: "omitted compatible", setting: "omitted"},
			{name: "false compatible", setting: "false"},
			{name: "omitted explicit multi", setting: "omitted", repos: []string{"example-repo", "another-repo"}, wantRepos: []string{"another-repo", "example-repo"}},
			{name: "false explicit multi", setting: "false", repos: []string{"example-repo", "another-repo"}, wantRepos: []string{"another-repo", "example-repo"}},
			{name: "false write default", setting: "false", level: "write", wantRepos: []string{"example-repo"}},
			{name: "restricted default", setting: "true", wantRepos: []string{"example-repo"}},
			{name: "restricted empty list", setting: "true", repos: []string{}, wantRepos: []string{"example-repo"}},
			{name: "restricted write", setting: "true", level: "write", wantRepos: []string{"example-repo"}},
			{name: "restricted explicit target", setting: "true", repos: []string{"example-repo"}, wantRepos: []string{"example-repo"}},
			{name: "restricted duplicate case", setting: "true", repos: []string{"EXAMPLE-REPO", "example-repo"}, wantRepos: []string{"example-repo"}},
			{name: "restricted other target", setting: "true", target: "another-repo", wantRepos: []string{"another-repo"}},
		} {
			t.Run(fmt.Sprintf("%s/external=%t", tc.name, external), func(t *testing.T) {
				grant := strings.Replace(repositoryGrant, "restrict_to_repository: true", "restrict_to_repository: "+tc.setting, 1)
				if tc.setting == "omitted" {
					grant = strings.Replace(repositoryGrant, "          restrict_to_repository: true\n", "", 1)
				}
				cfg, err := config.Load(repositoryConfigFile(t, grant, external))
				if err != nil {
					t.Fatal(err)
				}
				minter := &fakeMinter{token: githubapp.Token{Value: "synthetic-app", ExpiresAt: time.Now().Add(time.Hour)}}
				svc := newService(cfg, minter, nil)
				delegate := &fakeDelegate{}
				svc.delegate = delegate
				target := tc.target
				if target == "" {
					target = "example-repo"
				}
				payload := &tokenapi.TokenPayload{Repo: "example-org/" + target, Repositories: tc.repos}
				level := tc.level
				if level == "" {
					level = "read"
				} else {
					payload.Permissions = map[string]string{" Contents ": level}
				}
				result, err := svc.Issue(callerContext(), payload)
				if err != nil || result.Source != "app" {
					t.Fatalf("Issue = %#v, %v", result, err)
				}
				if !reflect.DeepEqual(minter.repos, tc.wantRepos) && !(len(minter.repos) == 0 && len(tc.wantRepos) == 0) {
					t.Fatalf("mint repositories = %v, want %v", minter.repos, tc.wantRepos)
				}
				if !reflect.DeepEqual(minter.perms, map[string]string{"contents": level}) || delegate.calls != 0 {
					t.Fatalf("mint permissions = %v, delegate=%d", minter.perms, delegate.calls)
				}
			})
		}
	}
}

func TestIssueOverlappingRepositoryRestriction(t *testing.T) {
	restricted := strings.Replace(repositoryGrant, "[example-repo, another-repo]", "[example-repo]", 1)
	restricted = strings.Replace(restricted, "{contents: write}", "{contents: read}", 1)
	broad := `
        - owner: "*"
          repositories: ["*"]
          max_permissions: {contents: write, members: read}
`
	for _, restrictedFirst := range []bool{false, true} {
		grants := broad + restricted
		if restrictedFirst {
			grants = restricted + broad
		}
		for _, tc := range []struct {
			name, target, wantError string
			repos                   []string
			perms                   map[string]string
			mintErr                 error
			wantDelegate            int
			wantRepos               []string
		}{
			{name: "default read", wantRepos: []string{"example-repo"}},
			{name: "broader grant write", perms: map[string]string{"contents": "write"}, wantRepos: []string{"example-repo"}},
			{name: "broader repositories denied", repos: []string{"example-repo", "another-repo"}, wantError: "forbidden"},
			{name: "broader mixed permissions denied", perms: map[string]string{"contents": "read", "members": "read"}, wantError: "forbidden"},
			{name: "restricted no installation", mintErr: githubapp.ErrNoInstallation, wantError: "forbidden", wantRepos: []string{"example-repo"}},
			{name: "other target stays wide", target: "another-repo"},
			{name: "other target can delegate", target: "another-repo", mintErr: githubapp.ErrNoInstallation, wantDelegate: 1},
		} {
			t.Run(fmt.Sprintf("%s/restricted-first=%t", tc.name, restrictedFirst), func(t *testing.T) {
				cfg, err := config.Load(repositoryConfigFile(t, grants, false))
				if err != nil {
					t.Fatal(err)
				}
				minter := &fakeMinter{err: tc.mintErr, token: githubapp.Token{Value: "synthetic-app"}}
				svc := newService(cfg, minter, nil)
				delegate := &fakeDelegate{}
				svc.delegate = delegate
				target := tc.target
				if target == "" {
					target = "example-repo"
				}
				result, err := svc.Issue(callerContext(), &tokenapi.TokenPayload{Repo: "example-org/" + target, Repositories: tc.repos, Permissions: tc.perms})
				if tc.wantError != "" {
					if got := serviceError(t, err).Name; got != tc.wantError {
						t.Fatalf("error = %s, want %s", got, tc.wantError)
					}
				} else if err != nil || result == nil {
					t.Fatalf("Issue = %#v, %v", result, err)
				}
				wantMints := 1
				if tc.wantError == "forbidden" && tc.mintErr == nil {
					wantMints = 0
				}
				if minter.calls != wantMints || delegate.calls != tc.wantDelegate {
					t.Fatalf("mint=%d delegate=%d", minter.calls, delegate.calls)
				}
				if tc.wantRepos != nil && !reflect.DeepEqual(minter.repos, tc.wantRepos) {
					t.Fatalf("mint repos=%v, want %v", minter.repos, tc.wantRepos)
				}
				if tc.target == "another-repo" && len(minter.repos) != 0 {
					t.Fatalf("unrestricted other target was narrowed: %v", minter.repos)
				}
				if tc.wantDelegate > 0 && result.Source != "gsa" {
					t.Fatalf("unrestricted delegation source=%s", result.Source)
				}
			})
		}
	}
}

func TestIssueAbsentOrFalseRestrictionStillDelegates(t *testing.T) {
	for _, external := range []bool{false, true} {
		for _, omit := range []bool{false, true} {
			t.Run(fmt.Sprintf("external=%t/omitted=%t", external, omit), func(t *testing.T) {
				grant := strings.Replace(repositoryGrant, "restrict_to_repository: true", "restrict_to_repository: false", 1)
				if omit {
					grant = strings.Replace(repositoryGrant, "          restrict_to_repository: true\n", "", 1)
				}
				cfg, err := config.Load(repositoryConfigFile(t, grant, external))
				if err != nil {
					t.Fatal(err)
				}
				minter := &fakeMinter{err: githubapp.ErrNoInstallation}
				svc := newService(cfg, minter, nil)
				delegate := &fakeDelegate{}
				svc.delegate = delegate
				result, err := svc.Issue(callerContext(), &tokenapi.TokenPayload{Repo: "example-org/example-repo"})
				if err != nil || result.Source != "gsa" || delegate.calls != 1 || len(minter.repos) != 0 {
					t.Fatalf("Issue=%#v, %v; repos=%v delegate=%d", result, err, minter.repos, delegate.calls)
				}
			})
		}
	}
}

func TestIssueRepositoryRestrictionReloadCache(t *testing.T) {
	for _, external := range []bool{false, true} {
		t.Run(fmt.Sprintf("external=%t", external), func(t *testing.T) {
			unrestricted := strings.Replace(repositoryGrant, "restrict_to_repository: true", "restrict_to_repository: false", 1)
			path := repositoryConfigFile(t, unrestricted, external)
			store, err := config.NewStore(path, nil)
			if err != nil {
				t.Fatal(err)
			}
			minter := &fakeMinter{token: githubapp.Token{Value: "synthetic-wide", ExpiresAt: time.Now().Add(time.Hour)}}
			svc := newService(store.Current(), minter, nil)
			svc.config = store
			delegate := &fakeDelegate{}
			svc.delegate = delegate
			issue := func(repos []string, want string) {
				t.Helper()
				result, err := svc.Issue(callerContext(), &tokenapi.TokenPayload{Repo: "example-org/example-repo", Repositories: repos})
				if err != nil || result.Token != want {
					t.Fatalf("Issue = %#v, %v, want %s", result, err, want)
				}
			}
			issue(nil, "synthetic-wide")
			issue([]string{"example-repo", "another-repo"}, "synthetic-wide")
			if minter.calls != 2 {
				t.Fatalf("wide mint count=%d", minter.calls)
			}
			policyPath := path
			if external {
				policyPath = filepath.Join(filepath.Dir(path), "policy.yaml")
			}
			data, err := os.ReadFile(policyPath)
			if err != nil {
				t.Fatal(err)
			}
			update := func(setting string, wantError bool) {
				t.Helper()
				if err := os.WriteFile(policyPath, []byte(strings.Replace(string(data), "restrict_to_repository: false", "restrict_to_repository: "+setting, 1)), 0o600); err != nil {
					t.Fatal(err)
				}
				if err := store.Reload(); (err != nil) != wantError {
					t.Fatalf("Reload(%s) = %v", setting, err)
				}
			}
			update("true", false)
			minter.token.Value = "synthetic-narrow"
			issue(nil, "synthetic-narrow")
			issue([]string{"example-repo"}, "synthetic-narrow")
			if minter.calls != 3 || !reflect.DeepEqual(minter.repos, []string{"example-repo"}) {
				t.Fatalf("narrow mint=%d repos=%v", minter.calls, minter.repos)
			}
			_, err = svc.Issue(callerContext(), &tokenapi.TokenPayload{Repo: "example-org/example-repo", Repositories: []string{"example-repo", "another-repo"}})
			if got := serviceError(t, err).Name; got != "forbidden" {
				t.Fatalf("expanded cached request = %s", got)
			}
			update("not-a-bool", true)
			issue(nil, "synthetic-narrow")
			update("false", false)
			issue(nil, "synthetic-wide")
			if minter.calls != 3 || delegate.calls != 0 {
				t.Fatalf("mint=%d delegate=%d", minter.calls, delegate.calls)
			}
		})
	}
}
