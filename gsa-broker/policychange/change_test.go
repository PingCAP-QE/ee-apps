package policychange

import (
	"bytes"
	"encoding/json"
	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/onboarding"
	"testing"
	"time"
)

const advisory = "GHSA-aaaa-bbbb-cccc"

func fixture() []byte {
	return []byte(`{"admin_user_id":2,"bot_user_id":1,"source_token_file":"source","invitation_token_file":"invites","admin_token_file":"admin","discovery":[{"upstream":"example/repo","upstream_repo_id":3,"owner":"security","revision":"r1","lease_seconds":3600,"renew_before_seconds":600}],"registrations":[]}`)
}
func TestPauseResume(t *testing.T) {
	now := time.Now().UTC()
	state := Observation{UpstreamID: 3, Advisory: advisory, At: now}
	op := Edit{Action: "pause", Upstream: "example/repo", Advisory: advisory}
	apply := func(b []byte) ([]byte, error) { return Apply(b, op, state, now) }
	paused, err := apply(fixture())
	if err != nil {
		t.Fatal(err)
	}
	if _, err = apply(paused); err == nil {
		t.Fatal("repeat pause")
	}
	op.Action = "resume"
	if _, err = apply(paused); err == nil {
		t.Fatal("resume before reconciliation")
	}
	state.Paused = true
	state.Clean = true
	state.Generation = 4
	next, err := apply(paused)
	if err != nil {
		t.Fatal(err)
	}
	var got onboarding.Config
	if json.Unmarshal(next, &got) != nil || got.Validate() != nil || len(got.Discovery[0].Paused) != 0 || got.Discovery[0].Resume[advisory] != 5 || got.AdminTokenFile != "admin" {
		t.Fatal("resume")
	}
	state.At = now.Add(-time.Hour)
	if _, err = apply(paused); err == nil {
		t.Fatal("stale")
	}
	state.At = now
	state.UpstreamID = 4
	if _, err = apply(paused); err == nil {
		t.Fatal("wrong upstream")
	}
	op = Edit{Action: "revise", Upstream: "example/repo", Revision: "r2", LeaseSeconds: 7200, RenewBefore: 600}
	state = Observation{UpstreamID: 3, At: now}
	if _, err = apply(next); err != nil {
		t.Fatal(err)
	}
	op.Revision = "r1"
	if _, err = apply(fixture()); err == nil {
		t.Fatal("unchanged revision")
	}
	if _, err = apply(bytes.Replace(fixture(), []byte("admin_user_id"), []byte("unknown"), 1)); err == nil {
		t.Fatal("bad baseline")
	}
}
