package credentials

import (
	"context"
	"errors"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/onboarding"
)

// The fixture bot is already a collaborator. No GitHub mutation is expected.
type discoverySource struct {
	*sourceStub
	manager bool
}

func (d discoverySource) Identity(ctx context.Context) (onboarding.User, error) {
	if d.manager {
		return onboarding.User{ID: 1, Login: "manager"}, nil
	}
	return onboarding.User{ID: 2, Login: "bot"}, nil
}
func (d discoverySource) Advisory(ctx context.Context, _ onboarding.Registration) (onboarding.Advisory, error) {
	a, err := d.sourceStub.Advisory(ctx, d.cfg.Registrations[0])
	a.Users[0].Login = "bot"
	return a, err
}

func (d discoverySource) Drafts(context.Context, string) ([]onboarding.Advisory, error) {
	return []onboarding.Advisory{{GHSA: d.cfg.Registrations[0].GHSA, State: "draft"}}, nil
}
func (d discoverySource) Pulls(context.Context, string) ([]onboarding.Pull, error) {
	var pr onboarding.Pull
	pr.State = "open"
	pr.Number = 1
	pr.Base.Ref = "main"
	pr.Base.Repo = &onboarding.Repository{ID: 10}
	pr.Head.Repo = &onboarding.Repository{ID: 11}
	pr.Head.SHA = strings.Repeat("a", 40)
	return []onboarding.Pull{pr}, nil
}
func (d discoverySource) ProbeRefs(context.Context, string) error { return nil }
func (d discoverySource) SetUsers(context.Context, onboarding.Registration, []string) (onboarding.Receipt, error) {
	return onboarding.Receipt{}, errors.New("unexpected grant")
}
func (d discoverySource) Invitations(context.Context) ([]onboarding.Invitation, error) {
	return nil, errors.New("unexpected list")
}
func (d discoverySource) Accept(context.Context, int64) (onboarding.Receipt, error) {
	return onboarding.Receipt{}, errors.New("unexpected invitation")
}

func TestDiscoveredSourceChecksLivePolicyAndLease(t *testing.T) {
	dir := t.TempDir()
	ledger := filepath.Join(dir, "ledger")
	store, err := onboarding.OpenStore(ledger)
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	now := time.Now().UTC()
	cfg := onboarding.Config{BotID: 2, AdminID: 1, AdminTokenFile: filepath.Join(dir, "admin"), InvitationTokenFile: filepath.Join(dir, "invite"), SourceTokenFile: filepath.Join(dir, "source"), Discovery: []onboarding.DiscoveryPolicy{{Upstream: "org/project", UpstreamID: 10, Owner: "team", Revision: "v1", LeaseSeconds: 90, RenewBefore: 30}}}
	for path, v := range map[string]string{cfg.AdminTokenFile: "manager-fixture", cfg.InvitationTokenFile: "invite-fixture", cfg.SourceTokenFile: "source-fixture"} {
		if err = os.WriteFile(path, []byte(v), 0600); err != nil {
			t.Fatal(err)
		}
	}
	c, err := onboarding.NewController(cfg, store)
	if err != nil {
		t.Fatal(err)
	}
	r := onboarding.Registration{Upstream: "org/project", UpstreamID: 10, GHSA: "GHSA-aaaa-bbbb-cccc", Fork: "org/private", ForkID: 11}
	stub := &sourceStub{cfg: &onboarding.Config{BotID: 2, Registrations: []onboarding.Registration{r}}}
	c.Admin = discoverySource{stub, true}
	c.Inviter = discoverySource{stub, false}
	c.Source = discoverySource{stub, false}
	c.Now = func() time.Time { return now }
	opts := Options{SnapshotGuard: store.SnapshotGuard(), ConfigFile: filepath.Join(dir, "config"), LedgerFile: filepath.Join(ledger, "ledger.json"), PolicyFile: filepath.Join(dir, "policy"), Reviewer: reviewerStub{}, Now: c.Now, NewSource: func(string) Source { return stub }}
	writeJSON(t, opts.ConfigFile, cfg)
	writeJSON(t, opts.PolicyFile, Policy{Relay: Identity{"broker", "relay"}, Callers: []Identity{{"ee-cd", "gsa-checkout"}}})
	handler := NewHandler(opts)
	request := func(path string, want int) {
		t.Helper()
		req := httptest.NewRequest("POST", path, strings.NewReader(`{"repo":"org/private"}`))
		req.Header.Set("Authorization", "Bearer relay-proof")
		req.Header.Set("X-GSA-Caller-Token", "caller-proof")
		w := httptest.NewRecorder()
		handler.ServeHTTP(w, req)
		if w.Code != want || (want != 200 && strings.Contains(w.Body.String(), "source-fixture")) {
			t.Fatalf("unexpected status %d, want %d", w.Code, want)
		}
	}
	for _, path := range []string{"/v1/registrations", "/v1/registrations/one/revoke"} {
		request(path, 404)
	}
	const path = "/v1/source-credential"
	for _, delta := range []time.Duration{0, 70 * time.Second} {
		now = now.Add(delta)
		if err = c.ReconcileAll(context.Background()); err != nil {
			t.Fatal(err)
		}
		request(path, 200)
	}
	now = now.Add(30 * time.Second)
	request(path, 200) // Original deadline has passed, renewal is effective.
	stub.onVerify = func() {
		paused := cfg
		paused.Discovery = append([]onboarding.DiscoveryPolicy(nil), cfg.Discovery...)
		paused.Discovery[0].Paused = []string{r.GHSA}
		writeJSON(t, opts.ConfigFile, paused)
	}
	request(path, 403) // Pause between the two reads must win.
	stub.onVerify = nil
	writeJSON(t, opts.ConfigFile, cfg)
	now = now.Add(time.Minute)
	request(path, 403) // VerifiedAt is fresh but the lease has expired.
}
