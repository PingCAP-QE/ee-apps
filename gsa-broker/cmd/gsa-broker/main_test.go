package main

import (
	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/management"
	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/onboarding"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

func TestCredentialListenerRejectsIntervalsOutsideFreshnessBudget(t *testing.T) {
	binary := filepath.Join(t.TempDir(), "gsa-broker")
	if out, err := exec.Command("go", "build", "-o", binary, ".").CombinedOutput(); err != nil {
		t.Fatalf("build: %v: %s", err, out)
	}
	for _, tc := range []struct {
		name, interval     string
		listener, rejected bool
	}{
		{"five minute listener", "5m", true, true},
		{"two minute listener", "2m", true, true},
		{"one minute listener", "1m", true, false},
		{"worker only", "5m", false, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ledger := filepath.Join(t.TempDir(), "ledger")
			args := []string{"-interval", tc.interval, "-ledger", ledger, "-config", filepath.Join(t.TempDir(), "missing.json")}
			if tc.listener {
				args = append(args, "-credential-listen", "127.0.0.1:0", "-credential-policy", "missing-policy", "-credential-tls-cert", "missing-cert", "-credential-tls-key", "missing-key")
			} else {
				args = append(args, "-once")
			}
			out, _ := exec.Command(binary, args...).CombinedOutput()
			_, statErr := os.Stat(ledger)
			rejected := strings.Contains(string(out), "credential_interval_too_long")
			if rejected != tc.rejected {
				t.Fatalf("interval rejection = %v, want %v; output: %s", rejected, tc.rejected, out)
			}
			if tc.rejected && !os.IsNotExist(statErr) {
				t.Fatal("invalid listener interval created a ledger before rejection")
			}
			if !tc.rejected && statErr != nil {
				t.Fatal("accepted interval did not reach worker initialization")
			}
		})
	}
}

func TestIncompleteManagementConfiguration(t *testing.T) {
	ledger := filepath.Join(t.TempDir(), "ledger")
	out, err := exec.Command("go", "run", ".", "-ledger", ledger, "-management-listen=127.0.0.1:0", "-once").CombinedOutput()
	if err == nil || !strings.Contains(string(out), "invalid_management_listener_config") {
		t.Fatal("missing policy accepted or incorrect rejection")
	}
	if _, err := os.Stat(ledger); !os.IsNotExist(err) {
		t.Error("ledger created before config validation")
	}
}

func TestManagementBoundary(t *testing.T) {
	var s management.Snapshots
	cfg := onboarding.Config{Discovery: []onboarding.DiscoveryPolicy{{UpstreamID: 123}}}
	s.Store(&onboarding.Snapshot{})
	invalidateChanged(&s, cfg, cfg)
	if s.Load() == nil {
		t.Fatal("unchanged round lost snapshot")
	}
	invalidateChanged(&s, cfg, onboarding.Config{})
	if s.Load() != nil {
		t.Fatal("old data visible during next round")
	}
	srv := managementServer(http.NotFoundHandler())
	if srv.ErrorLog == nil || srv.ErrorLog.Writer() != io.Discard {
		t.Fatal("TLS logs may expose raw errors")
	}
}
