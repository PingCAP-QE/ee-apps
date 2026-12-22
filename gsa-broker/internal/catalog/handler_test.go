package catalog

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/onboarding"
)

func TestDirectoryEnforcesReaderScopeAndListsEligiblePRs(t *testing.T) {
	now := time.Date(2026, 12, 21, 8, 0, 0, 0, time.UTC)
	dir := t.TempDir()
	cfg := onboarding.Config{
		AdminID: 1, BotID: 2, AdminTokenFile: "admin", InvitationTokenFile: "invites", SourceTokenFile: "source",
		CatalogReaders: map[string][]string{"reader": {"example/tidb"}, "other-reader": {"example/other"}},
	}
	ledger := onboarding.Ledger{Version: 2, Records: map[string]*onboarding.Record{}, Catalog: map[string]*onboarding.Observation{}}
	for i, upstream := range []string{"example/tidb", "example/other"} {
		upstreamID := int64(i + 10)
		policy := onboarding.DiscoveryPolicy{
			Upstream: upstream, UpstreamID: upstreamID, Owner: "ops", Revision: "r1", LeaseSeconds: 3600, RenewBefore: 600,
		}
		cfg.Discovery = append(cfg.Discovery, policy)
		policyJSON, err := json.Marshal(policy)
		if err != nil {
			t.Fatal(err)
		}
		hash := sha256.Sum256(policyJSON)
		reg := onboarding.Registration{
			OperationID: "operation-" + filepath.Base(upstream), ApprovedBy: "ops", ApprovedAt: now.Add(-time.Minute),
			ExpiresAt: now.Add(time.Hour), Enabled: true, Upstream: upstream, UpstreamID: upstreamID,
			GHSA: "GHSA-aaaa-bbbb-cccc", Fork: upstream + "-ghsa-aaaa-bbbb-cccc", ForkID: upstreamID + 10,
			InviterIDs: []int64{cfg.AdminID},
		}
		ledger.Records[reg.OperationID] = &onboarding.Record{
			Registration: reg, Fingerprint: reg.Fingerprint(), BotID: cfg.BotID, State: onboarding.AccessReady,
			VerifiedAt: now, Lease: &onboarding.Lease{AdminID: cfg.AdminID, PolicyHash: hex.EncodeToString(hash[:]), ExpiresAt: reg.ExpiresAt},
		}
		ledger.Catalog[reg.Scope()] = &onboarding.Observation{
			UpstreamID: upstreamID, GHSA: reg.GHSA, OperationID: reg.OperationID, Status: "active", ObservedAt: now,
			Fork: &onboarding.Repository{ID: reg.ForkID, FullName: reg.Fork, Private: true},
			Pulls: []onboarding.PullSummary{
				{Number: 7, State: "open", ForkHead: true},
				{Number: 3, State: "open", ForkHead: true},
				{Number: 8, State: "closed", ForkHead: true},
				{Number: 9, State: "open"},
			},
		}
	}
	configPath := filepath.Join(dir, "config.json")
	ledgerPath := filepath.Join(dir, "ledger.json")
	writeJSON(t, configPath, cfg)
	writeJSON(t, ledgerPath, ledger)
	handler := NewHandler(Options{
		ConfigFile: configPath, LedgerFile: ledgerPath, Now: func() time.Time { return now },
		VerifySubject: func(_ context.Context, raw string) (string, error) {
			switch raw {
			case "verified-reader":
				return "reader", nil
			case "verified-unlisted":
				return "unlisted", nil
			}
			return "", errors.New("invalid token")
		},
	})
	for _, tc := range []struct {
		name, method, token string
		status              int
		response            string
	}{
		{"anonymous", "GET", "", 401, ""},
		{"invalid token", "GET", "unsigned-reader", 401, ""},
		{"without grant", "GET", "verified-unlisted", 403, ""},
		{"read only", "POST", "verified-reader", 405, "Method Not Allowed\n"},
		{"scoped reader", "GET", "verified-reader", 200, `{"repositories":[{"repository":"example/tidb-ghsa-aaaa-bbbb-cccc","upstream":"example/tidb","pullNumbers":[3,7]}]}` + "\n"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			req := httptest.NewRequest(tc.method, "/web/api/gsa/build-sources", nil)
			req.Header.Set("X-User-Id", "reader")
			if tc.token != "" {
				req.Header.Set(tokenHeader, tc.token)
			}
			res := httptest.NewRecorder()
			handler.ServeHTTP(res, req)
			if res.Code != tc.status || res.Body.String() != tc.response || res.Header().Get("Cache-Control") != "no-store" {
				t.Fatalf("unexpected response: %d %q", res.Code, res.Body.String())
			}
		})
	}

	req := httptest.NewRequest(http.MethodGet, "/web/api/gsa/build-sources", nil)
	req.Header.Set(tokenHeader, "verified-reader")
	res := httptest.NewRecorder()
	cfg.Discovery[0].Paused = []string{"GHSA-aaaa-bbbb-cccc"}
	writeJSON(t, configPath, cfg)
	handler.ServeHTTP(res, req)
	if res.Code != 200 || res.Body.String() != "{\"repositories\":[]}\n" {
		t.Fatalf("paused registration appeared: %d %q", res.Code, res.Body.String())
	}
	cfg.Discovery[0].Paused = nil
	writeJSON(t, configPath, cfg)
	now = now.Add(4 * time.Minute)
	res = httptest.NewRecorder()
	handler.ServeHTTP(res, req)
	if res.Code != 200 || res.Body.String() != "{\"repositories\":[]}\n" {
		t.Fatalf("stale registration appeared: %d %q", res.Code, res.Body.String())
	}
}

func writeJSON(t *testing.T, path string, value any) {
	t.Helper()
	data, err := json.Marshal(value)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, data, 0600); err != nil {
		t.Fatal(err)
	}
}
