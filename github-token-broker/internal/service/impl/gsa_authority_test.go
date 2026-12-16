package impl

import (
	"context"
	"errors"
	"testing"

	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/authn"
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/authz"
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/config"
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/githubapp"
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/gsadelegate"
	tokenapi "github.com/PingCAP-QE/ee-apps/github-token-broker/internal/service/gen/token"
)

type fakeDelegate struct {
	calls       int
	err         error
	proof, repo string
}

func (f *fakeDelegate) Exchange(_ context.Context, _ config.GSA, _ string, proof, repo string) (string, error) {
	f.calls++
	f.proof, f.repo = proof, repo
	return "synthetic-source-credential", f.err
}

// Repository and caller grants for GSA belong to GSA's independent authority,
// not to the App policy. Discovery must never mint an unauthorized App token.
func TestGSAOwnsAuthorizationWithoutAppPolicyGrant(t *testing.T) {
	for _, caller := range []authz.Caller{{Namespace: "ci", ServiceAccount: "checkout"}, {Namespace: "gsa", ServiceAccount: "reader"}} {
		t.Run(caller.Namespace, func(t *testing.T) {
			cfg := testConfig(t, "read")
			cfg.GSA.URL = "https://gsa.example.com"
			cfg.GSA.RepositoryPatterns = []string{"*/*"}
			minter := &fakeMinter{lookupErr: githubapp.ErrNoInstallation}
			svc := newService(cfg, minter, nil)
			delegate := &fakeDelegate{}
			svc.delegate = delegate
			ctx := authn.WithCallerToken(authn.WithCaller(context.Background(), caller), "original-caller-proof")
			payload := &tokenapi.TokenPayload{Repo: "new-org/new-private-fork", Permissions: map[string]string{"contents": "read"}}
			for range 2 {
				result, err := svc.Issue(ctx, payload)
				if err != nil || result.Source != "gsa" || result.ExpiresAt != nil || result.InstallationID != nil {
					t.Fatalf("registered GSA source depended on App policy: %#v, %v", result, err)
				}
			}
			if minter.calls != 0 || minter.lookupCalls != 2 || delegate.calls != 2 || delegate.repo != payload.Repo || delegate.proof != "original-caller-proof" {
				t.Fatalf("wrong routing/caching: mint=%d discovery=%d delegation=%d", minter.calls, minter.lookupCalls, delegate.calls)
			}
		})
	}
}

func TestGSAIndependentAuthorityKeepsAppDenialsAndScopeBoundaries(t *testing.T) {
	for _, tc := range []struct {
		name                              string
		lookupErr                         error
		delegateErr                       error
		permissions                       map[string]string
		repositories                      []string
		noURL, noPattern, unauthenticated bool
		wantDiscovery, wantDelegation     int
		wantError                         string
	}{
		{name: "App covered", wantDiscovery: 1, wantError: "forbidden"},
		{name: "GitHub failure", lookupErr: errors.New("upstream failed"), wantDiscovery: 1, wantError: "forbidden"},
		{name: "GitHub timeout", lookupErr: context.DeadlineExceeded, wantDiscovery: 1, wantError: "forbidden"},
		{name: "GSA denied caller or registration", lookupErr: githubapp.ErrNoInstallation, delegateErr: gsadelegate.ErrDenied, wantDiscovery: 1, wantDelegation: 1, wantError: "forbidden"},
		{name: "GSA unavailable", lookupErr: githubapp.ErrNoInstallation, delegateErr: gsadelegate.ErrUnavailable, wantDiscovery: 1, wantDelegation: 1, wantError: "gsa_unavailable"},
		{name: "URL disabled", noURL: true, wantError: "forbidden"},
		{name: "route disabled", noPattern: true, wantError: "forbidden"},
		{name: "unauthenticated", unauthenticated: true, wantError: "unauthorized"},
		{name: "write", permissions: map[string]string{"contents": "write"}, wantError: "forbidden"},
		{name: "extra permission", permissions: map[string]string{"contents": "read", "pull_requests": "read"}, wantError: "forbidden"},
		{name: "multiple repositories", repositories: []string{"private-fork", "other"}, wantError: "forbidden"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cfg := testConfig(t, "read")
			if !tc.noURL {
				cfg.GSA.URL = "https://gsa.example.com"
			}
			if !tc.noPattern {
				cfg.GSA.RepositoryPatterns = []string{"*/*"}
			}
			minter := &fakeMinter{lookupErr: tc.lookupErr}
			svc := newService(cfg, minter, nil)
			delegate := &fakeDelegate{err: tc.delegateErr}
			svc.delegate = delegate
			ctx := authn.WithCallerToken(callerContext(), "original-caller-proof")
			if tc.unauthenticated {
				ctx = context.Background()
			}
			result, err := svc.Issue(ctx, &tokenapi.TokenPayload{Repo: "new-org/private-fork", Permissions: tc.permissions, Repositories: tc.repositories})
			if result != nil || serviceError(t, err).Name != tc.wantError {
				t.Fatalf("unexpected authorization result: %#v, %v", result, err)
			}
			if minter.calls != 0 || minter.lookupCalls != tc.wantDiscovery || delegate.calls != tc.wantDelegation {
				t.Fatalf("wrong routing: mint=%d discovery=%d delegation=%d", minter.calls, minter.lookupCalls, delegate.calls)
			}
		})
	}
}
