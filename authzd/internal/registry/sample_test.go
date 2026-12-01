package registry

import (
	"os"
	"testing"
)

func TestTiBuildSampleRegistryIsValid(t *testing.T) {
	data, err := os.ReadFile("../../policies/registry-v1.json")
	if err != nil {
		t.Fatal(err)
	}
	r, err := Parse(data)
	if err != nil {
		t.Fatalf("parse sample registry: %v", err)
	}
	if r.Version() != "1" {
		t.Fatalf("version = %q, want 1", r.Version())
	}
	// Every TiBuild operation that can reach the machine route needs a rule before
	// enforcement is considered; the count is pinned so a new operation without a
	// rule is a deliberate change to this test, not an accidental gap.
	if len(r.rules) != 22 {
		t.Fatalf("routes = %d, want 22", len(r.rules))
	}
	seen := map[string]struct{}{}
	for _, rule := range r.Rules() {
		if _, dup := seen[rule.ID]; dup {
			t.Fatalf("duplicate rule id %q", rule.ID)
		}
		seen[rule.ID] = struct{}{}
	}
	// TiBuild keeps object ownership in its own authorization, so the gateway
	// rules carry a capability check and no resource check. A resource check here
	// would make authzd resolve an owner it cannot see and deny by default.
	for _, rule := range r.Rules() {
		capability, resource := false, false
		for _, check := range rule.Checks {
			capability = capability || check.Object != ""
			resource = resource || check.ObjectFrom != ""
		}
		if !capability {
			t.Errorf("sample route %s must include a capability check", rule.ID)
		}
		if resource {
			t.Errorf("sample route %s must not include a resource check: ownership stays in the service", rule.ID)
		}
	}
	// The reviewed file states the intent; the deployment decides how far to
	// honour it through AUTHZD_DECISION_MODE, which can only weaken a rule. A rule
	// left in observe here is a second, easy-to-miss switch: the GCP deployment
	// served observe rules while its global mode said enforce, and rebuilding the
	// registry from this file would have silently stopped enforcing. If a route
	// really needs staging, change this test in the same commit so the exception
	// shows up in review.
	for _, rule := range r.Rules() {
		if rule.Mode != "enforce" {
			t.Errorf("sample route %s mode = %q, want enforce; downgrade at deployment time through AUTHZD_DECISION_MODE", rule.ID, rule.Mode)
		}
	}
}
