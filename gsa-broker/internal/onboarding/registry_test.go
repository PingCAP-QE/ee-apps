package onboarding

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
)

func registryFixture(t *testing.T, regs []Registration) (*Store, *Registry, Config, string) {
	t.Helper()
	dir := t.TempDir()
	store, err := OpenStore(filepath.Join(dir, "ledger"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { store.Close() })
	cfg := Config{BotID: 2, AdminID: 1, AdminTokenFile: "admin-token", InvitationTokenFile: "invite-token", SourceTokenFile: "source-token", Registrations: regs}
	path := filepath.Join(store.dir, "registry.json")
	if err := ImportRegistry(cfg, store, path); err != nil {
		t.Fatal(err)
	}
	registry, err := OpenRegistry(store.dir, path)
	if err != nil {
		t.Fatal(err)
	}
	cfg.Registrations = nil
	config := filepath.Join(dir, "config.json")
	writeRegistryConfig(t, config, cfg)
	return store, registry, cfg, config
}
func writeRegistryConfig(t *testing.T, path string, cfg Config) {
	t.Helper()
	b, err := json.Marshal(cfg)
	if err != nil {
		t.Fatal(err)
	}
	if err = os.WriteFile(path, b, 0600); err != nil {
		t.Fatal(err)
	}
}
func TestRegistryImportPreservesFingerprintsAndRejectsDualSources(t *testing.T) {
	reg := registration()
	store, r, cfg, path := registryFixture(t, []Registration{reg})
	got, err := r.LoadConfig(path)
	if err != nil || len(got.Registrations) != 1 || got.Registrations[0].Fingerprint() != reg.Fingerprint() {
		t.Fatal("import changed approval", err)
	}
	if err := ImportRegistry(got, store, r.path); err == nil {
		t.Fatal("import overwrote registry")
	}
	cfg.Registrations = []Registration{reg}
	writeRegistryConfig(t, path, cfg)
	if _, err := r.LoadConfig(path); err == nil {
		t.Fatal("Secret and API became competing sources")
	}
	cfg.Registrations = nil
	cfg.BotID = 3
	writeRegistryConfig(t, path, cfg)
	if _, err := r.LoadConfig(path); err == nil {
		t.Fatal("registry silently accepted another bot identity")
	}
	for _, target := range []string{filepath.Join(store.dir, "ledger.json"), filepath.Join(store.dir, "writer.lock"), filepath.Join(t.TempDir(), "registry.json")} {
		if _, err := OpenRegistry(store.dir, target); err == nil {
			t.Fatal("registry escaped the ledger lock or overwrote history")
		}
	}
}
func TestRegistryReadNeverFallsBackOnMissingCorruptOrPublicData(t *testing.T) {
	for _, kind := range []string{"missing", "invalid", "duplicate key", "unknown field", "public", "symlink"} {
		t.Run(kind, func(t *testing.T) {
			_, r, _, path := registryFixture(t, nil)
			switch kind {
			case "missing":
				os.Remove(r.path)
			case "invalid":
				os.WriteFile(r.path, []byte(`{`), 0600)
			case "duplicate key":
				os.WriteFile(r.path, []byte(`{"version":1,"version":1}`), 0600)
			case "unknown field":
				b, _ := os.ReadFile(r.path)
				b = append(b[:len(b)-1], []byte(`,"unknown":true}`)...)
				os.WriteFile(r.path, b, 0600)
			case "public":
				os.Chmod(r.path, 0644)
			case "symlink":
				target := r.path + ".other"
				os.Rename(r.path, target)
				os.Symlink(target, r.path)
			}
			if _, err := r.LoadConfig(path); err == nil {
				t.Fatal("unsafe registry accepted")
			}
		})
	}
}
func TestRegistryCreateReplayRevokeAndNewApproval(t *testing.T) {
	store, r, _, path := registryFixture(t, nil)
	reg := registration()
	key, hash := strings.Repeat("a", 64), strings.Repeat("b", 64)
	entry, replay, err := r.Create(reg, key, hash, testNow)
	if err != nil || replay {
		t.Fatal(err)
	}
	reopened, err := OpenRegistry(store.dir, r.path)
	if err != nil {
		t.Fatal(err)
	}
	if e, found, err := reopened.Replay(key, hash); err != nil || !found || e.Registration.OperationID != entry.Registration.OperationID {
		t.Fatal("lost idempotency on restart")
	}
	if _, _, err := r.Replay(key, strings.Repeat("c", 64)); !errors.Is(err, ErrRegistrationConflict) {
		t.Fatal("key reuse changed request")
	}
	other := reg
	other.OperationID = "new-operation"
	if _, _, err := r.Create(other, strings.Repeat("c", 64), hash, testNow); !errors.Is(err, ErrRegistrationConflict) {
		t.Fatal("duplicate live advisory accepted")
	}
	revoked, err := r.Revoke(reg.OperationID, "operator", testNow)
	if err != nil || revoked.Registration.Enabled {
		t.Fatal(err)
	}
	again, err := r.Revoke(reg.OperationID, "another-operator", testNow.Add(time.Minute))
	if err != nil || again.RevokedBy != "operator" || !again.RevokedAt.Equal(*revoked.RevokedAt) {
		t.Fatal("repeat revoke changed its audit")
	}
	if replayed, found, err := r.Replay(key, hash); err != nil || !found || replayed.Registration.Enabled {
		t.Fatal("idempotent retry reactivated a revoked approval")
	}
	if _, _, err := r.Create(other, strings.Repeat("c", 64), hash, testNow); err != nil {
		t.Fatal(err)
	}
	cfg, err := r.LoadConfig(path)
	if err != nil || len(cfg.Registrations) != 1 || cfg.Registrations[0].OperationID != "new-operation" {
		t.Fatal("new operation lost or collided with withdrawn scope", err)
	}
	if old, err := r.Get(reg.OperationID); err != nil || old.Registration.Enabled {
		t.Fatal("old audit history discarded")
	}
}
func TestRegistryRevocationWaitsForCredentialLeaseAndFailsClosedOnWriteError(t *testing.T) {
	_, r, _, path := registryFixture(t, []Registration{registration()})
	unlock := r.Lease()
	started := make(chan struct{})
	done := make(chan error, 1)
	go func() { close(started); _, err := r.Revoke("op-1", "operator", testNow); done <- err }()
	<-started
	select {
	case <-done:
		t.Fatal("revoke acknowledged while authorization was emitting a credential")
	case <-time.After(20 * time.Millisecond):
	}
	unlock()
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	cfg, err := r.LoadConfig(path)
	if err != nil || cfg.Registrations[0].Enabled {
		t.Fatal("revocation not durable")
	}
	r.write = func([]byte) error { return io.ErrShortWrite }
	reg := registration()
	reg.OperationID = "op-2"
	if _, _, err := r.Create(reg, strings.Repeat("a", 64), strings.Repeat("b", 64), testNow); !errors.Is(err, ErrLedgerPersistence) {
		t.Fatal("persistence failure was not fatal")
	}
	if _, err := r.LoadConfig(path); err == nil {
		t.Fatal("continued issuing after uncertain persistence")
	}
}
func TestRegistryConcurrentCreateProducesOneDurableApproval(t *testing.T) {
	_, r, _, _ := registryFixture(t, nil)
	var wg sync.WaitGroup
	errs := make(chan error, 16)
	for i := 0; i < 16; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			_, _, err := r.Create(registration(), strings.Repeat("a", 64), strings.Repeat("b", 64), testNow)
			errs <- err
		}()
	}
	wg.Wait()
	close(errs)
	for err := range errs {
		if err != nil {
			t.Fatal(err)
		}
	}
	d, err := r.read()
	if err != nil || len(d.Entries) != 1 {
		t.Fatal("concurrent retries created duplicate approvals")
	}
}
func TestAPIRegistryDrivesExistingControllerWithdrawal(t *testing.T) {
	c, h := fixture(t)
	ready(t, c)
	c.Config.AdminTokenFile = "admin"
	c.Config.InvitationTokenFile = "invite"
	c.Config.SourceTokenFile = "source"
	path := filepath.Join(c.Store.dir, "registry.json")
	if err := ImportRegistry(c.Config, c.Store, path); err != nil {
		t.Fatal(err)
	}
	r, err := OpenRegistry(c.Store.dir, path)
	if err != nil {
		t.Fatal(err)
	}
	static := c.Config
	static.Registrations = nil
	cfgpath := filepath.Join(t.TempDir(), "config.json")
	writeRegistryConfig(t, cfgpath, static)
	if _, err = r.Revoke("op-1", "authenticated-operator", testNow); err != nil {
		t.Fatal(err)
	}
	c.Config, err = r.LoadConfig(cfgpath)
	if err != nil {
		t.Fatal(err)
	}
	if err = c.ReconcileAll(context.Background()); err != nil {
		t.Fatal(err)
	}
	if c.Store.Records["op-1"].State != Revoked || c.Store.Records["op-1"].ManagedGrant || hasBot(Advisory{Users: h.users}, 2) {
		t.Fatal("API desired state did not withdraw managed access")
	}
	if len(h.users) != 1 || h.users[0].Login != "maintainer" {
		t.Fatal("withdrawal removed an unrelated collaborator")
	}
}
