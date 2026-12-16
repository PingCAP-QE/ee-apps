package credentials

import (
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/onboarding"
)

func TestAPIRevocationBlocksCredentialsWithOldReadyLedger(t *testing.T) {
	now := time.Now().UTC()
	dir := t.TempDir()
	ledger := filepath.Join(dir, "ledger")
	store, err := onboarding.OpenStore(ledger)
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	reg := onboarding.Registration{OperationID: "approved-one", ApprovedBy: "operator", ApprovedAt: now.Add(-time.Hour), ExpiresAt: now.Add(time.Hour), Enabled: true, UpstreamID: 10, Upstream: "org/project", GHSA: "GHSA-aaaa-bbbb-cccc", ForkID: 11, Fork: "org/private", InviterIDs: []int64{1}}
	cfg := onboarding.Config{BotID: 2, AdminID: 1, AdminTokenFile: "admin-token", InvitationTokenFile: "invite-token", SourceTokenFile: filepath.Join(dir, "source-token"), Registrations: []onboarding.Registration{reg}}
	path := filepath.Join(ledger, "registry.json")
	if err = onboarding.ImportRegistry(cfg, store, path); err != nil {
		t.Fatal(err)
	}
	registry, err := onboarding.OpenRegistry(ledger, path)
	if err != nil {
		t.Fatal(err)
	}
	static := cfg
	static.Registrations = nil
	opts := Options{ConfigFile: filepath.Join(dir, "config.json"), LedgerFile: filepath.Join(ledger, "ledger.json"), PolicyFile: filepath.Join(dir, "policy.json"), Reviewer: reviewerStub{}, Now: func() time.Time { return now }, LoadConfig: registry.LoadConfig, AuthorizationLease: registry.Lease}
	writeJSON(t, opts.ConfigFile, static)
	writeJSON(t, opts.PolicyFile, Policy{Relay: Identity{"broker", "relay"}, Callers: []Identity{{"ee-cd", "gsa-checkout"}}})
	token := "fixture-private-source-credential"
	if err = os.WriteFile(cfg.SourceTokenFile, []byte(token), 0600); err != nil {
		t.Fatal(err)
	}
	store.Records[reg.OperationID] = &onboarding.Record{Registration: reg, Fingerprint: reg.Fingerprint(), BotID: 2, State: onboarding.AccessReady, VerifiedAt: now, SourceCredentialFingerprint: onboarding.CredentialFingerprint(token)}
	if err = store.Save(); err != nil {
		t.Fatal(err)
	}
	source := &sourceStub{cfg: &cfg}
	opts.NewSource = func(string) Source { return source }
	call := func() *httptest.ResponseRecorder {
		r := httptest.NewRequest("POST", "/v1/source-credential", strings.NewReader(`{"repo":"org/private"}`))
		r.Header.Set("Authorization", "Bearer relay-proof")
		r.Header.Set("X-GSA-Caller-Token", "caller-proof")
		w := httptest.NewRecorder()
		NewHandler(opts).ServeHTTP(w, r)
		return w
	}
	if w := call(); w.Code != 200 {
		t.Fatalf("registered source denied: %d", w.Code)
	}
	// Keep one real authorization in flight while a management revoke starts.
	entered, release := make(chan struct{}), make(chan struct{})
	source.onVerify = func() { close(entered); <-release }
	response := make(chan *httptest.ResponseRecorder, 1)
	go func() { response <- call() }()
	<-entered
	started, revoked := make(chan struct{}), make(chan error, 1)
	go func() {
		close(started)
		_, e := registry.Revoke(reg.OperationID, "authenticated-operator", now)
		revoked <- e
	}()
	<-started
	select {
	case err := <-revoked:
		t.Fatalf("revoke acknowledged during authorization: %v", err)
	case <-time.After(20 * time.Millisecond):
	}
	close(release)
	if w := <-response; w.Code != 200 {
		t.Fatalf("in-flight authorized request failed: %d", w.Code)
	}
	if err = <-revoked; err != nil {
		t.Fatal(err)
	}
	source.onVerify = nil
	// No controller pass changes this ledger: the registry must be authoritative now.
	if store.Records[reg.OperationID].State != onboarding.AccessReady {
		t.Fatal("test lost old readiness observation")
	}
	if w := call(); w.Code != 403 || strings.Contains(w.Body.String(), token) {
		t.Fatal("revoke did not block stale readiness")
	}
	reopened, err := onboarding.OpenRegistry(ledger, path)
	if err != nil {
		t.Fatal(err)
	}
	opts.LoadConfig = reopened.LoadConfig
	opts.AuthorizationLease = reopened.Lease
	if w := call(); w.Code != 403 {
		t.Fatal("restart lost revocation")
	}
}
