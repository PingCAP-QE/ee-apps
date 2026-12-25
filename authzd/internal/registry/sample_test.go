package registry

import (
	"os"
	"reflect"
	"strings"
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
	// Pin the total so changes to the sample registry are reviewed explicitly.
	if len(r.rules) != 115 {
		t.Fatalf("routes = %d, want 115", len(r.rules))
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
	// needs staging, pin the exception here. Browser reads intentionally
	// observe while the OpenFGA read grants are being verified.
	for _, rule := range r.Rules() {
		wantMode := "enforce"
		if rule.Route == "tibuild-v2-browser" && !strings.HasPrefix(rule.Path, "/tibuild/api/v2/builds/") {
			switch rule.Method {
			case "GET", "HEAD", "OPTIONS":
				wantMode = "observe"
				want := []Check{{Object: "capability:tibuild.devbuild.read", Relation: "read"}}
				if !reflect.DeepEqual(rule.Checks, want) {
					t.Errorf("browser read %s checks = %+v, want the read capability", rule.ID, rule.Checks)
				}
			default:
				t.Errorf("unexpected browser mutation %s", rule.ID)
			}
		}
		if rule.Mode != wantMode {
			t.Errorf("sample route %s mode = %q, want %s", rule.ID, rule.Mode, wantMode)
		}
	}
}

// TestApprovedCapabilityVocabulary pins the capability names the owners approved
// on 2026-12-01. The vocabulary is the granularity at which a caller can be
// granted something, so a rename or a split changes the meaning of every grant;
// it belongs in review, not in a refactor. Add or rename here only together with
// the grant matrix and the deployment that updates the relationship tuples.
func TestApprovedCapabilityVocabulary(t *testing.T) {
	data, err := os.ReadFile("../../policies/registry-v1.json")
	if err != nil {
		t.Fatal(err)
	}
	r, err := Parse(data)
	if err != nil {
		t.Fatalf("parse sample registry: %v", err)
	}

	approved := []string{
		"tibuild_legacy:devbuilds",
		"tibuild_scenario:dev", "tibuild_scenario:refresh", "tibuild_scenario:hotfix", "tibuild_scenario:gsa",
		"capability:github.token",
		"capability:tibuild.artifact.read",
		"capability:tibuild.artifact.sync",
		"capability:tibuild.devbuild.read",
		"capability:tibuild.hotfix",
		"capability:tibuild.hotfix.read",
		"capability:tibuild.publish.delivery",
		"capability:tibuild.publish.images",
		"capability:tibuild.publish.request",
		"capability:tibuild.publish.request.read",
		"capability:tibuild.publish.units",
		"capability:tibuild.publish.units.read",
		"capability:tibuild.tidbcloud.cloudconfig",
		"capability:tibuild.tidbcloud.kernel-image",
		"capability:tibuild.tidbcloud.tcms",
	}
	want := make(map[string]struct{}, len(approved))
	for _, name := range approved {
		want[name] = struct{}{}
	}

	got := map[string]struct{}{}
	for _, rule := range r.Rules() {
		for _, check := range rule.Checks {
			if check.Object != "" {
				got[check.Object] = struct{}{}
			}
		}
	}

	for name := range want {
		if _, ok := got[name]; !ok {
			t.Errorf("approved capability %q is not used by any rule", name)
		}
	}
	for name := range got {
		if _, ok := want[name]; !ok {
			t.Errorf("rule references capability %q, which is not in the approved vocabulary", name)
		}
	}
}

// Both public TiBuild hostnames must resolve to the same enforced permissions.
// Exercise the real matcher so missing aliases and path precedence errors fail
// before the registry is copied into the GitOps deployment.
func TestTiBuildHostnameAliases(t *testing.T) {
	data, err := os.ReadFile("../../policies/registry-v1.json")
	if err != nil {
		t.Fatal(err)
	}
	r, err := Parse(data)
	if err != nil {
		t.Fatal(err)
	}
	counts := map[string]int{}
	for _, rule := range r.Rules() {
		if rule.Route != "tibuild-v2-machine" {
			continue
		}
		counts[rule.Host]++
		if rule.Host != "prow.tidb.net" {
			continue
		}
		t.Run(rule.ID, func(t *testing.T) {
			parts := strings.Split(rule.Path, "/")
			for i, part := range parts {
				if strings.HasPrefix(part, "{") {
					parts[i] = "42"
				}
			}
			request := Request{Host: rule.Host, Route: rule.Route, Method: rule.Method, ExternalPath: strings.Join(parts, "/")}
			oldMatch, ok := r.Match(request)
			if !ok || oldMatch.Rule.ID != rule.ID {
				t.Fatalf("old hostname did not select %s: %+v", rule.ID, oldMatch)
			}
			request.Host = "prow.pingcap.net"
			newMatch, ok := r.Match(request)
			if !ok || newMatch.Rule.ID != rule.ID+"-prow-pingcap-net" {
				t.Fatalf("new hostname did not select the alias of %s: %+v", rule.ID, newMatch)
			}
			// Only the rule ID and hostname may differ; checks, enforcement,
			// priority, route, method and path must stay identical.
			newMatch.Rule.ID = oldMatch.Rule.ID
			newMatch.Rule.Host = oldMatch.Rule.Host
			if !reflect.DeepEqual(oldMatch, newMatch) {
				t.Fatalf("hostname aliases differ: old=%+v new=%+v", oldMatch, newMatch)
			}
			request.Host = "unregistered.pingcap.net"
			if _, ok := r.Match(request); ok {
				t.Fatal("unregistered hostname matched a TiBuild rule")
			}
		})
	}
	if !reflect.DeepEqual(counts, map[string]int{"prow.tidb.net": 37, "prow.pingcap.net": 37}) {
		t.Fatalf("TiBuild hostname coverage = %v, want 37 rules for each public hostname", counts)
	}
	for _, host := range []string{"prow.tidb.net", "prow.pingcap.net"} {
		for _, request := range []Request{
			{Host: host, Route: "tibuild-v2-machine", Method: "GET", ExternalPath: "/tibuild/api/v2/not-registered"},
			{Host: host, Route: "tibuild-v2-machine", Method: "DELETE", ExternalPath: "/tibuild/api/v2/devbuilds"},
		} {
			if _, ok := r.Match(request); ok {
				t.Errorf("unregistered request matched: %+v", request)
			}
		}
	}
}

func TestTiBuildBrowserRouteContract(t *testing.T) {
	data, err := os.ReadFile("../../policies/registry-v1.json")
	if err != nil {
		t.Fatal(err)
	}
	r, err := Parse(data)
	if err != nil {
		t.Fatal(err)
	}
	for _, host := range []string{"prow.tidb.net", "prow.pingcap.net"} {
		request := Request{Host: host, Route: "tibuild-v2-browser", Method: "POST", ExternalPath: "/tibuild/api/v2/devbuilds"}
		for _, path := range []string{"/tibuild/api/v2/devbuilds", "/tibuild/api/v2/devbuilds/42/rerun", "/tibuild/api/v2/hotfix"} {
			request.ExternalPath = path
			if _, ok := r.Match(request); ok {
				t.Errorf("unexpected browser write on %s %s", host, path)
			}
		}
		for _, method := range []string{"GET", "HEAD", "OPTIONS"} {
			request.Method = method
			for _, path := range []string{"/tibuild/web", "/tibuild/assets/index.js", "/tibuild/api/v2/devbuilds", "/tibuild/api/v2/devbuilds/42"} {
				request.ExternalPath = path
				if match, ok := r.Match(request); ok {
					t.Errorf("retired browser route matched %s %s %s: %s", host, method, path, match.Rule.ID)
				}
			}
			for _, path := range []string{
				"/tibuild/api/v2/me",
				"/tibuild/api/v2/devbuilds/capabilities",
				"/tibuild/oauth2/callback",
				"/tibuild/logout",
			} {
				request.ExternalPath = path
				if result, ok := r.Match(request); !ok || result.Rule.Mode != "observe" {
					t.Errorf("%s %s %s authorization = %+v, want the observed read capability", host, method, path, result)
				}
			}
		}
	}
}

func TestScenarioRerunRoutes(t *testing.T) {
	data, err := os.ReadFile("../../policies/registry-v1.json")
	if err != nil {
		t.Fatal(err)
	}
	r, err := Parse(data)
	if err != nil {
		t.Fatal(err)
	}
	for _, scenario := range []string{"dev", "hotfix", "gsa", "refresh", "other"} {
		for _, route := range []string{"tibuild-v2-browser", "tibuild-v2-machine"} {
			req := Request{Host: "prow.pingcap.net", Route: route, Method: "POST", ExternalPath: "/tibuild/api/v2/builds/" + scenario + "/42/rerun"}
			match, ok := r.Match(req)
			allowed := scenario != "other"
			if ok != allowed {
				t.Errorf("%s %s match=%v", route, scenario, ok)
			}
			if !ok {
				continue
			}
			want := Check{Object: "tibuild_scenario:" + scenario, Relation: "access"}
			if route == "tibuild-v2-browser" && scenario != "dev" {
				want.PrincipalSource = PrincipalGoogleWorkspaceEmail
			}
			if !reflect.DeepEqual(match.Rule.Checks, []Check{want}) {
				t.Errorf("%s %s checks=%+v", route, scenario, match.Rule.Checks)
			}
		}
	}
}

func TestLegacyBuildMachineGrants(t *testing.T) {
	data, err := os.ReadFile("../../policies/registry-v1.json")
	if err != nil {
		t.Fatal(err)
	}
	r, err := Parse(data)
	if err != nil {
		t.Fatal(err)
	}
	for _, host := range []string{"prow.pingcap.net", "prow.tidb.net"} {
		for _, op := range []struct{ method, path string }{{"GET", ""}, {"GET", "/42"}, {"POST", ""}} {
			req := Request{Host: host, Route: "tibuild-v2-machine", Method: op.method, ExternalPath: "/tibuild/api/v2/devbuilds" + op.path}
			match, ok := r.Match(req)
			want := []Check{{Object: "tibuild_legacy:devbuilds", Relation: "access"}}
			if !ok || match.Rule.Mode != "enforce" || !reflect.DeepEqual(match.Rule.Checks, want) {
				t.Errorf("%+v: unexpected grant %+v", req, match)
			}
		}
	}
}
