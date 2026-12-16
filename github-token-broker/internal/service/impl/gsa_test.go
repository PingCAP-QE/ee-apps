package impl

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/githubapp"
	tokenserver "github.com/PingCAP-QE/ee-apps/github-token-broker/internal/service/gen/http/token/server"
	tokenapi "github.com/PingCAP-QE/ee-apps/github-token-broker/internal/service/gen/token"
	goahttp "goa.design/goa/v3/http"
)

func TestIssueMintFailuresAreTerminal(t *testing.T) {
	var gsaCalls atomic.Int32
	gsa := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		gsaCalls.Add(1)
		fmt.Fprint(w, `{"token":"unscoped-source-credential","source":"gsa"}`)
	}))
	defer gsa.Close()

	for _, url := range []string{"", gsa.URL} {
		for _, mintErr := range []error{
			githubapp.ErrNoInstallation,
			fmt.Errorf("discovery: %w", githubapp.ErrNoInstallation),
			errors.New("synthetic-sensitive-upstream-detail"),
			context.DeadlineExceeded,
			context.Canceled,
		} {
			t.Run(fmt.Sprintf("gsa=%t/%s", url != "", mintErr), func(t *testing.T) {
				cfg := testConfig(t, "read")
				cfg.GSA.URL = url
				minter := &fakeMinter{err: mintErr}
				svc := newService(cfg, minter, nil)
				var log bytes.Buffer
				svc.logger = slog.New(slog.NewJSONHandler(&log, nil))
				result, err := svc.Issue(callerContext(), &tokenapi.TokenPayload{Repo: "example-org/example-repo"})
				if result != nil {
					t.Fatal("failed scoped issuance returned a credential")
				}
				gerr := serviceError(t, err)
				if gerr.Name != "forbidden" || gerr.Message != "repository-scoped App authorization is unavailable" {
					t.Fatalf("expected terminal scope denial, got %#v", gerr)
				}
				response := httptest.NewRecorder()
				if err := tokenserver.EncodeIssueError(goahttp.ResponseEncoder, nil)(context.Background(), response, err); err != nil {
					t.Fatal(err)
				}
				if response.Code != http.StatusForbidden || response.Header().Get("goa-error") != "forbidden" || minter.calls != 1 {
					t.Fatalf("response=%d, discriminator=%q, mint calls=%d", response.Code, response.Header().Get("goa-error"), minter.calls)
				}
				if strings.Contains(response.Body.String()+log.String(), "synthetic-sensitive-upstream-detail") || strings.Contains(response.Body.String(), "unscoped-source-credential") {
					t.Fatal("denial exposed upstream details or a source credential")
				}
				if !strings.Contains(log.String(), "repository-scoped App authorization failed") {
					t.Fatal("scope denial has no server-side diagnostic")
				}
			})
		}
	}
	if gsaCalls.Load() != 0 {
		t.Fatalf("requested an unscoped GSA PAT %d times", gsaCalls.Load())
	}
}

func TestGSAConfigurationDoesNotChangeScopedAppIssuance(t *testing.T) {
	cfg := testConfig(t, "read")
	cfg.GSA.URL = "https://gsa.example.com"
	minter := &fakeMinter{token: githubapp.Token{Value: "synthetic-app"}}
	svc := newService(cfg, minter, nil)
	result, err := svc.Issue(callerContext(), &tokenapi.TokenPayload{Repo: "example-org/example-repo"})
	if err != nil {
		t.Fatal(err)
	}
	if result.Source != "app" || result.Token != "synthetic-app" || len(minter.repos) != 1 || minter.repos[0] != "example-repo" {
		t.Fatalf("App credential is not scoped: result=%#v repos=%v", result, minter.repos)
	}
}
