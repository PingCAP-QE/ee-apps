package catalog

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/onboarding"
)

func TestAdvisoryForksForRequestedUpstream(t *testing.T) {
	now := time.Date(2026, 12, 21, 8, 0, 0, 0, time.UTC)
	dir := t.TempDir()
	cfg := onboarding.Config{
		AdminID: 1, BotID: 2, AdminTokenFile: "admin", InvitationTokenFile: "invites", SourceTokenFile: "source",
	}
	ledger := onboarding.Ledger{Version: 2, Records: map[string]*onboarding.Record{}, Catalog: map[string]*onboarding.Observation{}}
	for i, fixture := range []struct {
		upstream string
		fork     string
		pulls    []onboarding.PullSummary
	}{
		{"example/tidb", "example/tidb-ghsa-aaaa-bbbb-cccc", []onboarding.PullSummary{
			{Number: 7, State: "open", ForkHead: true},
			{Number: 3, State: "open", ForkHead: true},
			{Number: 8, State: "closed", ForkHead: true},
			{Number: 9, State: "open"},
		}},
		{"example/other", "example/private-security-fork", []onboarding.PullSummary{
			{Number: 1, State: "closed", ForkHead: true},
		}},
	} {
		upstream := fixture.upstream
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
			GHSA: "GHSA-aaaa-bbbb-cccc", Fork: fixture.fork, ForkID: upstreamID + 10,
			InviterIDs: []int64{cfg.AdminID},
		}
		ledger.Records[reg.OperationID] = &onboarding.Record{
			Registration: reg, Fingerprint: reg.Fingerprint(), BotID: cfg.BotID, State: onboarding.AccessReady,
			VerifiedAt: now, Lease: &onboarding.Lease{AdminID: cfg.AdminID, PolicyHash: hex.EncodeToString(hash[:]), ExpiresAt: reg.ExpiresAt},
		}
		ledger.Catalog[reg.Scope()] = &onboarding.Observation{
			UpstreamID: upstreamID, GHSA: reg.GHSA, OperationID: reg.OperationID, Status: "active", ObservedAt: now,
			Fork:  &onboarding.Repository{ID: reg.ForkID, FullName: reg.Fork, Private: true},
			Pulls: fixture.pulls,
		}
	}
	configPath := filepath.Join(dir, "config.json")
	ledgerPath := filepath.Join(dir, "ledger.json")
	writeJSON(t, configPath, cfg)
	writeJSON(t, ledgerPath, ledger)
	handler := NewHandler(Options{
		ConfigFile: configPath, LedgerFile: ledgerPath, Now: func() time.Time { return now },
	})
	for _, tc := range []struct {
		name, key string
		status    int
		response  string
	}{
		{"invalid repository key", "example~tidb~other", 400, ""},
		{"unknown upstream", "example~absent", 200, "{\"forks\":[]}\n"},
		{"requested upstream", "example~tidb", 200, `{"forks":[{"advisoryId":"GHSA-aaaa-bbbb-cccc","repository":"example/tidb-ghsa-aaaa-bbbb-cccc","openPullRequestNumbers":[3,7]}]}` + "\n"},
		{"custom fork with no open PRs", "example~other", 200, `{"forks":[{"advisoryId":"GHSA-aaaa-bbbb-cccc","repository":"example/private-security-fork","openPullRequestNumbers":[]}]}` + "\n"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			req := httptest.NewRequest(http.MethodGet, "/v1/upstreams/"+tc.key+"/advisory-forks", nil)
			req.Header.Set("Accept", "application/xml")
			res := httptest.NewRecorder()
			handler.ServeHTTP(res, req)
			contentType := ""
			if tc.status == 200 {
				contentType = "application/json"
			}
			if res.Code != tc.status || res.Body.String() != tc.response || res.Header().Get("Cache-Control") != "no-store" ||
				res.Header().Get("Content-Type") != contentType || res.Header().Get("Goa-Error") != "" {
				t.Fatalf("unexpected response: %d %q", res.Code, res.Body.String())
			}
		})
	}

	req := httptest.NewRequest(http.MethodGet, "/v1/upstreams/example~tidb/advisory-forks", nil)
	res := httptest.NewRecorder()
	cfg.Discovery[0].Paused = []string{"GHSA-aaaa-bbbb-cccc"}
	writeJSON(t, configPath, cfg)
	handler.ServeHTTP(res, req)
	if res.Code != 200 || res.Body.String() != "{\"forks\":[]}\n" {
		t.Fatalf("paused registration appeared: %d %q", res.Code, res.Body.String())
	}
	cfg.Discovery[0].Paused = nil
	writeJSON(t, configPath, cfg)
	now = now.Add(4 * time.Minute)
	res = httptest.NewRecorder()
	handler.ServeHTTP(res, req)
	if res.Code != 200 || res.Body.String() != "{\"forks\":[]}\n" {
		t.Fatalf("stale registration appeared: %d %q", res.Code, res.Body.String())
	}
	if err := os.Remove(ledgerPath); err != nil {
		t.Fatal(err)
	}
	res = httptest.NewRecorder()
	handler.ServeHTTP(res, req)
	if res.Code != 503 || res.Body.Len() != 0 || res.Header().Get("Cache-Control") != "no-store" || res.Header().Get("Goa-Error") != "" {
		t.Fatalf("unexpected ledger outage response: %d %q %v", res.Code, res.Body.String(), res.Header())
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
