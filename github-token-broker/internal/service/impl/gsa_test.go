package impl

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/authn"
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/config"
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/githubapp"
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/gsadelegate"
	tokenserver "github.com/PingCAP-QE/ee-apps/github-token-broker/internal/service/gen/http/token/server"
	tokenapi "github.com/PingCAP-QE/ee-apps/github-token-broker/internal/service/gen/token"
	goahttp "goa.design/goa/v3/http"
	"log/slog"
	"net/http/httptest"
	"strings"
	"testing"
)

type fakeDelegate struct {
	calls       int
	err         error
	proof, repo string
}

func (f *fakeDelegate) Exchange(_ context.Context, _ config.GSA, _ string, proof, repo string) (string, error) {
	f.calls++
	f.proof = proof
	f.repo = repo
	if f.err != nil {
		return "", f.err
	}
	return "source-test-credential", nil
}
func TestGSADelegationOnlyOnNoInstallation(t *testing.T) {
	for _, tc := range []struct {
		name, url string
		mintErr   error
		denied    bool
		want      int
	}{
		{name: "unconfigured short circuit", mintErr: githubapp.ErrNoInstallation},
		{name: "App covered", url: "https://gsa.example.com"},
		{name: "no installation", url: "https://gsa.example.com", mintErr: githubapp.ErrNoInstallation, want: 1},
		{name: "upstream error", url: "https://gsa.example.com", mintErr: errors.New("github failed")},
		{name: "policy denial", url: "https://gsa.example.com", mintErr: githubapp.ErrNoInstallation, denied: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cfg := testConfig(t, "read")
			cfg.GSA.URL = tc.url
			svc := newService(cfg, &fakeMinter{err: tc.mintErr, token: githubapp.Token{Value: "app-test-credential"}}, nil)
			delegate := &fakeDelegate{}
			svc.delegate = delegate
			ctx := authn.WithCallerToken(callerContext(), "original-caller-proof")
			repo := "example-org/example-repo"
			if tc.denied {
				repo = "example-org/denied"
			}
			result, err := svc.Issue(ctx, &tokenapi.TokenPayload{Repo: repo})
			if tc.name == "unconfigured short circuit" && (err == nil || serviceError(t, err).Name != "not_found") {
				t.Fatal("unconfigured provider must preserve original not_found")
			}
			if tc.name == "App covered" && (err != nil || result.Source != "app") {
				t.Fatal("configured GSA provider changed normal App issuance")
			}
			if delegate.calls != tc.want {
				t.Fatalf("delegate calls %d want %d", delegate.calls, tc.want)
			}
			if tc.want > 0 && (delegate.proof != "original-caller-proof" || delegate.repo != repo) {
				t.Fatal("caller proof or repository lost")
			}
		})
	}
}
func TestGSAIsNotCachedAndCannotExpandScope(t *testing.T) {
	cfg := testConfig(t, "write")
	cfg.GSA.URL = "https://gsa.example.com"
	svc := newService(cfg, &fakeMinter{err: githubapp.ErrNoInstallation}, nil)
	delegate := &fakeDelegate{}
	svc.delegate = delegate
	for range 2 {
		result, err := svc.Issue(callerContext(), &tokenapi.TokenPayload{Repo: "example-org/example-repo"})
		if err != nil || result.Source != "gsa" || result.ExpiresAt != nil || result.InstallationID != nil {
			t.Fatalf("wrong GSA result: %v", err)
		}
	}
	if delegate.calls != 2 {
		t.Fatal("GSA credential was cached")
	}
	for _, payload := range []*tokenapi.TokenPayload{
		{Repo: "example-org/example-repo", Permissions: map[string]string{"contents": "write"}},
		{Repo: "example-org/example-repo", Repositories: []string{"example-repo", "another-repo"}},
	} {
		if _, err := svc.Issue(callerContext(), payload); err == nil {
			t.Fatal("expanded GSA credential request allowed")
		}
	}
	if delegate.calls != 2 {
		t.Fatal("expanded request reached GSA")
	}
	for _, err := range []error{gsadelegate.ErrDenied, gsadelegate.ErrUnavailable} {
		delegate.err = err
		if _, got := svc.Issue(callerContext(), &tokenapi.TokenPayload{Repo: "example-org/example-repo"}); got == nil {
			t.Fatal("GSA failure accepted")
		}
	}
}

func TestGSAUnavailableHasTerminalErrorCode(t *testing.T) {
	cfg := testConfig(t, "read")
	cfg.GSA.URL = "https://gsa.example.com"
	svc := newService(cfg, &fakeMinter{err: githubapp.ErrNoInstallation}, nil)
	svc.delegate = &fakeDelegate{err: gsadelegate.ErrUnavailable}
	_, err := svc.Issue(callerContext(), &tokenapi.TokenPayload{Repo: "example-org/example-repo"})
	if got := serviceError(t, err).Name; got != "gsa_unavailable" {
		t.Fatalf("error name = %q, want terminal gsa_unavailable", got)
	}
	response := httptest.NewRecorder()
	if encodeErr := tokenserver.EncodeIssueError(goahttp.ResponseEncoder, nil)(context.Background(), response, err); encodeErr != nil {
		t.Fatal(encodeErr)
	}
	if response.Code != 503 || response.Header().Get("goa-error") != "gsa_unavailable" {
		t.Fatal("wire response lost the terminal GSA error discriminator")
	}
}

func TestUnsupportedGSAScopesKeepNotFound(t *testing.T) {
	cfg := testConfig(t, "write")
	cfg.GSA.URL = "https://gsa.example.com"
	svc := newService(cfg, &fakeMinter{err: githubapp.ErrNoInstallation}, nil)
	delegate := &fakeDelegate{}
	svc.delegate = delegate
	for _, payload := range []*tokenapi.TokenPayload{
		{Repo: "example-org/example-repo", Permissions: map[string]string{"contents": "write"}},
		{Repo: "example-org/example-repo", Repositories: []string{"example-repo", "another-repo"}},
	} {
		_, err := svc.Issue(callerContext(), payload)
		if got := serviceError(t, err).Name; got != "not_found" {
			t.Fatalf("unsupported scope returned %s instead of original not_found", got)
		}
	}
	if delegate.calls != 0 {
		t.Fatal("unsupported scope delegated")
	}
}

func TestGSASuccessEmitsTokenFreeAudit(t *testing.T) {
	cfg := testConfig(t, "read")
	cfg.GSA.URL = "https://gsa.example.com"
	svc := newService(cfg, &fakeMinter{err: githubapp.ErrNoInstallation}, nil)
	svc.delegate = &fakeDelegate{}
	var log bytes.Buffer
	svc.logger = slog.New(slog.NewJSONHandler(&log, nil))
	ctx := authn.WithCallerToken(callerContext(), "original-caller-proof")
	if _, err := svc.Issue(ctx, &tokenapi.TokenPayload{Repo: "example-org/example-repo"}); err != nil {
		t.Fatal(err)
	}
	var event map[string]any
	if err := json.Unmarshal(log.Bytes(), &event); err != nil {
		t.Fatal("successful GSA issuance has no audit event")
	}
	for key, want := range map[string]string{"msg": "issued github token", "namespace": "ci", "service_account": "checkout", "owner": "example-org", "repository": "example-repo", "source": "gsa"} {
		if event[key] != want {
			t.Fatalf("missing audit field %s", key)
		}
	}
	if event["permissions"].(map[string]any)["contents"] != "read" {
		t.Fatal("missing permissions")
	}
	for _, secret := range []string{"source-test-credential", "original-caller-proof"} {
		if strings.Contains(log.String(), secret) {
			t.Fatal("audit exposed credentials")
		}
	}
}
