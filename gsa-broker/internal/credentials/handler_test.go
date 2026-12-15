package credentials

import (
	"context"
	"encoding/json"
	"errors"
	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/onboarding"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

type reviewerStub struct{}

func (reviewerStub) Review(_ context.Context, token string) (Identity, error) {
	switch token {
	case "relay-proof":
		return Identity{"broker", "relay"}, nil
	case "caller-proof":
		return Identity{"ee-cd", "gsa-checkout"}, nil
	case "builder-proof":
		return Identity{"ee-cd", "image-releaser"}, nil
	}
	return Identity{}, errors.New("invalid proof")
}

type sourceStub struct {
	cfg      *onboarding.Config
	changed  string
	onVerify func()
}

func (s *sourceStub) Identity(context.Context) (onboarding.User, error) {
	if s.changed == "identity outage" {
		return onboarding.User{}, context.DeadlineExceeded
	}
	if s.changed == "rate limit" {
		return onboarding.User{}, &onboarding.APIError{Status: 429}
	}
	if s.changed == "rate limit 403" {
		return onboarding.User{}, &onboarding.APIError{Status: 403, RetryAt: time.Now().Add(time.Minute)}
	}
	if s.changed == "github forbidden" {
		return onboarding.User{}, &onboarding.APIError{Status: 403}
	}
	if s.onVerify != nil {
		s.onVerify()
	}
	id := s.cfg.BotID
	if s.changed == "identity" {
		id++
	}
	return onboarding.User{ID: id}, nil
}
func (s *sourceStub) Repo(_ context.Context, name string) (onboarding.Repository, error) {
	if s.changed == "repo outage" {
		return onboarding.Repository{}, &onboarding.APIError{Status: 503}
	}
	r := s.cfg.Registrations[0]
	id := r.ForkID
	if name == r.Upstream {
		id = r.UpstreamID
	}
	if s.changed == "repo" {
		id++
	}
	return onboarding.Repository{ID: id, FullName: name, Private: s.changed != "public"}, nil
}
func (s *sourceStub) Advisory(_ context.Context, r onboarding.Registration) (onboarding.Advisory, error) {
	if s.changed == "advisory outage" {
		return onboarding.Advisory{}, errors.New("upstream transport error with private details")
	}
	state := "draft"
	if s.changed == "published" {
		state = "published"
	}
	users := []onboarding.User{{ID: s.cfg.BotID}}
	if s.changed == "removed" {
		users = nil
	}
	return onboarding.Advisory{GHSA: r.GHSA, State: state, Fork: &onboarding.Repository{ID: r.ForkID, FullName: r.Fork, Private: true}, Users: users}, nil
}
func writeJSON(t *testing.T, path string, v any) {
	t.Helper()
	b, e := json.Marshal(v)
	if e != nil {
		t.Fatal(e)
	}
	if e = os.WriteFile(path, b, 0600); e != nil {
		t.Fatal(e)
	}
}
func TestCredentialEndpointAuthorizationAndRevocation(t *testing.T) {
	for _, tc := range []string{"ok", "no relay", "no caller", "builder", "unregistered", "disabled", "expired", "stale", "blocked", "fingerprint", "identity", "repo", "public", "published", "removed", "concurrent revoke", "rotation", "pre-request rotation", "legacy readiness", "identity outage", "repo outage", "advisory outage", "rate limit", "rate limit 403", "github forbidden", "source missing"} {
		t.Run(tc, func(t *testing.T) {
			now := time.Now().UTC()
			dir := t.TempDir()
			cfg := onboarding.Config{BotID: 2, AdminID: 1, AdminTokenFile: filepath.Join(dir, "admin"), InvitationTokenFile: filepath.Join(dir, "invite"), SourceTokenFile: filepath.Join(dir, "source"), Registrations: []onboarding.Registration{{OperationID: "op", ApprovedBy: "operator", ApprovedAt: now.Add(-time.Hour), ExpiresAt: now.Add(time.Hour), Enabled: true, UpstreamID: 10, Upstream: "org/project", GHSA: "GHSA-aaaa-bbbb-cccc", ForkID: 11, Fork: "org/private", InviterIDs: []int64{1}}}}
			r := cfg.Registrations[0]
			record := &onboarding.Record{Registration: r, Fingerprint: r.Fingerprint(), BotID: 2, State: onboarding.AccessReady, VerifiedAt: now}
			if tc == "disabled" {
				cfg.Registrations[0].Enabled = false
			}
			if tc == "expired" {
				cfg.Registrations[0].ExpiresAt = now.Add(-time.Second)
			}
			if tc == "stale" {
				record.VerifiedAt = now.Add(-4 * time.Minute)
			}
			if tc == "blocked" {
				record.State = onboarding.Blocked
			}
			if tc == "fingerprint" {
				record.Fingerprint = "bad"
			}
			opts := Options{ConfigFile: filepath.Join(dir, "config.json"), LedgerFile: filepath.Join(dir, "ledger.json"), PolicyFile: filepath.Join(dir, "policy.json"), Reviewer: reviewerStub{}, Now: func() time.Time { return now }}
			writeJSON(t, opts.ConfigFile, cfg)
			ledgerData, err := json.Marshal(map[string]*onboarding.Record{"op": record})
			if err != nil {
				t.Fatal(err)
			}
			var ledger map[string]map[string]any
			if err := json.Unmarshal(ledgerData, &ledger); err != nil {
				t.Fatal(err)
			}
			if tc != "legacy readiness" {
				ledger["op"]["source_credential_fingerprint"] = "37a34c91e7b8bdbfd02bf8da5d17dded656460232bc7b377ca928131636f47a0"
			}
			writeJSON(t, opts.LedgerFile, ledger)
			writeJSON(t, opts.PolicyFile, Policy{Relay: Identity{"broker", "relay"}, Callers: []Identity{{"ee-cd", "gsa-checkout"}}})
			os.WriteFile(cfg.SourceTokenFile, []byte("private-source-credential"), 0600)
			if tc == "pre-request rotation" {
				os.WriteFile(cfg.SourceTokenFile, []byte("replacement-token"), 0600)
			}
			if tc == "source missing" {
				if err := os.Remove(cfg.SourceTokenFile); err != nil {
					t.Fatal(err)
				}
			}
			source := &sourceStub{cfg: &cfg, changed: tc}
			if tc == "concurrent revoke" {
				source.onVerify = func() { cfg.Registrations[0].Enabled = false; writeJSON(t, opts.ConfigFile, cfg) }
			}
			if tc == "rotation" {
				source.onVerify = func() { os.WriteFile(cfg.SourceTokenFile, []byte("rotated-source-credential"), 0600) }
			}
			opts.NewSource = func(token string) Source {
				if token != "private-source-credential" {
					t.Error("wrong source credential")
				}
				return source
			}
			repo := "org/private"
			if tc == "unregistered" {
				repo = "org/other"
			}
			req := httptest.NewRequest("POST", "/v1/source-credential", strings.NewReader(`{"repo":"`+repo+`"}`))
			req.Header.Set("Authorization", "Bearer relay-proof")
			req.Header.Set("X-GSA-Caller-Token", "caller-proof")
			if tc == "no relay" {
				req.Header.Del("Authorization")
			}
			if tc == "no caller" {
				req.Header.Del("X-GSA-Caller-Token")
			}
			if tc == "builder" {
				req.Header.Set("X-GSA-Caller-Token", "builder-proof")
			}
			response := httptest.NewRecorder()
			NewHandler(opts).ServeHTTP(response, req)
			if tc == "ok" {
				if response.Code != http.StatusOK || !strings.Contains(response.Body.String(), `"source":"gsa"`) {
					t.Fatalf("valid request denied: %d", response.Code)
				}
			} else if response.Code == 200 || strings.Contains(response.Body.String(), "private-source-credential") {
				t.Fatalf("denied request exposed credential: %d", response.Code)
			}
			if strings.HasSuffix(tc, "outage") || strings.HasPrefix(tc, "rate limit") || tc == "source missing" {
				if response.Code != 503 {
					t.Fatalf("dependency outage returned %d, want 503", response.Code)
				}
			}
			if tc == "github forbidden" && response.Code != 403 {
				t.Fatal("actual GitHub denial must return 403")
			}
			if strings.Contains(response.Body.String(), "private details") {
				t.Fatal("dependency error details exposed")
			}
			if response.Header().Get("Cache-Control") != "no-store" {
				t.Fatal("response permits caching")
			}
		})
	}
}
