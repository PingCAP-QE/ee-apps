package credentials

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/onboarding"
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

func TestCredentialHTTPContract(t *testing.T) {
	policy := filepath.Join(t.TempDir(), "policy.json")
	writeJSON(t, policy, Policy{Relay: Identity{"broker", "relay"}, Callers: []Identity{{"ee-cd", "gsa-checkout"}}})
	handler := NewHandler(Options{PolicyFile: policy, Reviewer: reviewerStub{}})
	const exchange = "/v1/source-credential"
	for _, tc := range []struct {
		name, method, path, body string
		relay, caller            bool
		status                   int
	}{
		{"health", http.MethodGet, "/healthz", "", false, false, 200},
		{"encoded health link", http.MethodGet, "/%68ealthz", "", false, false, 200},
		{"wrong health method", http.MethodHead, "/healthz", "", false, false, 404},
		{"wrong exchange method", http.MethodGet, exchange, "", false, false, 404},
		{"unknown route", http.MethodPost, exchange + "/", "", false, false, 404},
		{"duplicate separator", http.MethodPost, "/v1//source-credential", "", false, false, 404},
		{"encoded slash", http.MethodPost, "/v1%2Fsource-credential", "", false, false, 404},
		{"encoded exchange link", http.MethodPost, "/v1/source%2Dcredential", "{", false, true, 401},
		{"unsupported method", "BREW", exchange, "", false, false, 404},
		{"relay before decode", http.MethodPost, exchange, "{", false, true, 401},
		{"caller before decode", http.MethodPost, exchange, "{", true, false, 403},
		{"empty body", http.MethodPost, exchange, "", true, true, 400},
		{"unknown attribute", http.MethodPost, exchange, `{"repo":"org/repo","detail":"private input"}`, true, true, 400},
		{"trailing value", http.MethodPost, exchange, `{"repo":"org/repo"} {}`, true, true, 400},
		{"oversized body", http.MethodPost, exchange, `{"repo":"org/repo"}` + strings.Repeat(" ", 4096), true, true, 400},
		{"empty repo", http.MethodPost, exchange, `{"repo":""}`, true, true, 400},
	} {
		t.Run(tc.name, func(t *testing.T) {
			req := httptest.NewRequest(tc.method, tc.path, strings.NewReader(tc.body))
			req.Header.Set("Accept", "application/xml")
			if tc.relay {
				req.Header.Set("Authorization", "Bearer relay-proof")
			}
			if tc.caller {
				req.Header.Set("X-GSA-Caller-Token", "caller-proof")
			}
			res := httptest.NewRecorder()
			handler.ServeHTTP(res, req)
			body := `{"error":"credential_unavailable"}`
			if tc.status == 200 {
				body = `{"status":"ok"}`
			}
			if res.Code != tc.status || res.Body.String() != body || res.Header().Get("Content-Type") != "application/json" ||
				res.Header().Get("Cache-Control") != "no-store" || res.Header().Get("Pragma") != "no-cache" ||
				res.Header().Get("Goa-Error") != "" || res.Header().Get("Allow") != "" {
				t.Fatalf("unexpected response: %d %s %v", res.Code, res.Body, res.Header())
			}
		})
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
				if response.Code != http.StatusOK || response.Body.String() != `{"token":"private-source-credential","source":"gsa"}`+"\n" {
					t.Fatalf("unexpected credential success response: %d", response.Code)
				}
			} else if response.Code == 200 || response.Body.String() != `{"error":"credential_unavailable"}` {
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
