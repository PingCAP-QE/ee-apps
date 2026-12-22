package onboarding

import (
	"encoding/json"
	"strings"
	"testing"
	"time"
)

func TestReadProjection(t *testing.T) {
	r := registration()
	p := DiscoveryPolicy{Upstream: r.Upstream, UpstreamID: r.UpstreamID, Revision: "r1", LeaseSeconds: 3600, RenewBefore: 600}
	o := &Observation{UpstreamID: r.UpstreamID, GHSA: r.GHSA, Status: "waiting_pr", ObservedAt: testNow, Pulls: []PullSummary{{Number: 3, State: "closed", Head: "PRIVATE", Base: "PRIVATE"}}}
	other := &Observation{UpstreamID: 77, GHSA: "GHSA-xxxx-yyyy-zzzz", Status: "waiting_fork"}
	cfg := Config{Discovery: []DiscoveryPolicy{p, {UpstreamID: 77, Upstream: "hidden/hidden"}}}
	s := &Store{Ledger: Ledger{Version: 2, Catalog: map[string]*Observation{r.Scope(): o, other.scope(): other}, Records: map[string]*Record{}}}
	snap := s.Project(cfg, 10, testNow, false)
	if len(snap.Items) != 1 || len(snap.Policies) != 1 || snap.Items[0].Status != "waiting_pr" {
		t.Fatal(snap)
	}
	id := snap.Items[0].ID
	o.Pulls[0].Number = 8
	if snap.Items[0].Pulls[0].Number != 3 {
		t.Fatal("mutable snapshot")
	}
	o.OperationID = r.OperationID
	rec := &Record{Registration: r, State: AccessReady, ManagedGrant: true, VerifiedAt: testNow.Add(-time.Hour), Reason: "PRIVATE", Lease: &Lease{ExpiresAt: testNow.Add(time.Hour), Revision: "r1", PolicyHash: "PRIVATE"}, SourceCredentialFingerprint: "PRIVATE"}
	s.Records[r.OperationID] = rec
	o.Status = "access_unavailable"
	snap = s.Project(cfg, 10, testNow, true)
	a := snap.Items[0]
	if a.ID != id || a.Operation == nil || a.Operation.LeaseUntil == nil || !snap.Incomplete || a.Operation.Reason != "unavailable" {
		t.Fatal(a)
	}
	data, _ := json.Marshal(snap)
	for _, secret := range []string{"PRIVATE", "hidden", "xxxx-yyyy", r.OperationID, "Fingerprint", "approved_by"} {
		if strings.Contains(string(data), secret) {
			t.Fatal("unsafe projection")
		}
	}
	rec.State = Revoked
	rec.Lease.EndReason = "paused"
	o.Suppressed = "paused"
	o.Status = "cleanup_pending"
	a = s.Project(cfg, 10, testNow, false).Items[0]
	if !a.Paused || !a.Operation.CleanupPending {
		t.Fatal(a)
	}
	rec.Lease = nil
	rec.ManagedGrant = false
	cfg.Registrations = []Registration{r}
	cfg.Discovery = nil
	a = s.Project(cfg, 10, testNow, false).Items[0]
	if a.Source != "fixed" || a.Operation.FixedUntil == nil || a.Operation.CleanupPending || a.Paused {
		t.Fatal(a)
	}
	if s.Project(cfg, 77, testNow, false) != nil {
		t.Fatal("removed upstream still visible")
	}
}

func TestReplacementAndFailedRefresh(t *testing.T) {
	r := registration()
	rec := &Record{Registration: r, State: AccessReady, Reason: "redacted", ManagedGrant: true}
	s := &Store{Ledger: Ledger{Records: map[string]*Record{r.OperationID: rec}}}
	cfg := Config{Registrations: []Registration{r}}
	current := func() Item { return s.Project(cfg, r.UpstreamID, testNow, false).Items[0] }
	if current().Status != "access_unavailable" {
		t.Error("failed check still marked ready")
	}
	rec.RetryAt = testNow.Add(time.Hour)
	if current().Status != "backoff" {
		t.Error("retry invisible")
	}
	old := current().Operation.ID
	rec.State = Revoked
	rec.Lease = &Lease{ExpiresAt: testNow, EndReason: "policy_disabled"}
	cfg.Registrations[0].OperationID = "new"
	a := current()
	if a.Status != "cleanup_pending" || a.Operation == nil || a.Operation.ID != old || !a.Operation.CleanupPending {
		t.Error("lost previous cleanup")
	}
}
