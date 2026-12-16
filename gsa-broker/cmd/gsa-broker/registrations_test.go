package main

import (
	"bytes"
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/onboarding"
)

func TestRegistrationCLIImportAndInvalidModes(t *testing.T) {
	binary := filepath.Join(t.TempDir(), "gsa-broker")
	if out, err := exec.Command("go", "build", "-o", binary, ".").CombinedOutput(); err != nil {
		t.Fatalf("build: %v: %s", err, out)
	}
	for _, args := range [][]string{{"-registration-policy", "policy"}, {"-import-registrations"}, {"-registration-file", "registry.json"}, {"-registration-file", "registry.json", "-import-registrations", "-once"}, {"-registration-file", "registry.json", "-import-registrations", "-credential-listen", "127.0.0.1:0"}} {
		ledger := filepath.Join(t.TempDir(), "ledger")
		args = append(args, "-ledger", ledger)
		out, err := exec.Command(binary, args...).CombinedOutput()
		if err == nil || !strings.Contains(string(out), "invalid_registration_api_config") {
			t.Fatal("invalid registration mode was accepted")
		}
		if _, err = os.Stat(ledger); !os.IsNotExist(err) {
			t.Fatal("invalid mode created ledger")
		}
	}
	dir := t.TempDir()
	ledger := filepath.Join(dir, "ledger")
	store, err := onboarding.OpenStore(ledger)
	if err != nil {
		t.Fatal(err)
	}
	now := time.Now().UTC()
	reg := onboarding.Registration{OperationID: "approved-one", ApprovedBy: "operator", ApprovedAt: now.Add(-time.Hour), ExpiresAt: now.Add(time.Hour), Enabled: true, UpstreamID: 10, Upstream: "example-org/repo", GHSA: "GHSA-aaaa-bbbb-cccc", ForkID: 20, Fork: "example-org/private-fork", InviterIDs: []int64{1}}
	store.Records[reg.OperationID] = &onboarding.Record{Registration: reg, Fingerprint: reg.Fingerprint(), BotID: 2, State: onboarding.Revoked, Reason: "collaborator_removed"}
	if err = store.Save(); err != nil {
		t.Fatal(err)
	}
	store.Close()
	ledgerBefore, err := os.ReadFile(filepath.Join(ledger, "ledger.json"))
	if err != nil {
		t.Fatal(err)
	}
	config := filepath.Join(dir, "config.json")
	cfg := onboarding.Config{BotID: 2, AdminID: 1, AdminTokenFile: "missing-admin-token", InvitationTokenFile: "missing-invite-token", SourceTokenFile: "missing-source-token", Registrations: []onboarding.Registration{reg}}
	data, _ := json.Marshal(cfg)
	if err = os.WriteFile(config, data, 0600); err != nil {
		t.Fatal(err)
	}
	registry := filepath.Join(ledger, "registry.json")
	args := []string{"-config", config, "-ledger", ledger, "-registration-file", registry, "-import-registrations"}
	// Import must not read these absent PATs, call GitHub, or reset revoked ownership history.
	out, err := exec.Command(binary, args...).CombinedOutput()
	if err != nil || strings.TrimSpace(string(out)) != "registrations_imported" {
		t.Fatalf("offline import failed: %v: %s", err, out)
	}
	ledgerAfter, err := os.ReadFile(filepath.Join(ledger, "ledger.json"))
	if err != nil || !bytes.Equal(ledgerBefore, ledgerAfter) {
		t.Fatal("import rewrote withdrawal history")
	}
	before, err := os.ReadFile(registry)
	if err != nil {
		t.Fatal(err)
	}
	if _, err = exec.Command(binary, args...).CombinedOutput(); err == nil {
		t.Fatal("import silently replaced authoritative registry")
	}
	after, err := os.ReadFile(registry)
	if err != nil || !bytes.Equal(before, after) {
		t.Fatal("second import changed registry")
	}
	// Runtime mode rejects two desired lists before TLS/TokenReview initialization.
	runtimeArgs := []string{"-config", config, "-ledger", ledger, "-registration-file", registry, "-registration-policy", "missing-policy", "-credential-listen", "127.0.0.1:0"}
	out, err = exec.Command(binary, runtimeArgs...).CombinedOutput()
	if err == nil || !strings.Contains(string(out), "registration_api_unavailable") {
		t.Fatal("file mode accepted registrations remaining in Secret")
	}
}
