package policychange

import (
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/authz"
	"gopkg.in/yaml.v3"
	"testing"
)

func TestScopedEdit(t *testing.T) {
	raw := []byte("rules:\n- caller: {namespace: ci, service_account: runner}\n  allow:\n  - owner: example\n    repositories: [demo]\n    max_permissions: {contents: read}\n")
	g := Grant{Owner: "example", Repositories: []string{"docs"}, MaxPermissions: map[string]string{"contents": "write"}}
	op := Edit{Action: "add", Caller: "ci/runner", Grant: &g}
	guard := func(owner, repo string) bool { return owner == "example" && repo == "docs" }
	apply := func(b []byte) ([]byte, error) { return Apply(b, op, guard) }
	next, err := apply(raw)
	if err != nil {
		t.Fatal(err)
	}
	if _, err = apply(next); err == nil {
		t.Fatal("duplicate grant")
	}
	op.Action = "replace"
	op.Rule = 1
	op.Entry = 2
	g.MaxPermissions["contents"] = "read"
	changed, err := apply(next)
	if err != nil {
		t.Fatal(err)
	}
	var p authz.Policy
	if yaml.Unmarshal(changed, &p) != nil || p.Validate() != nil || p.Rules[0].Allow[1].MaxPermissions["contents"] != "read" {
		t.Fatal("replace")
	}
	for _, bad := range []string{"*", "d?cs", "security-fork", "../other", ""} {
		g.Repositories = []string{bad}
		if _, err = apply(next); err == nil {
			t.Fatal("unsafe edit")
		}
	}
	op = Edit{Action: "revoke", Caller: "ci/runner", Rule: 1, Entry: 1}
	if _, err = apply(raw); err == nil {
		t.Fatal("empty")
	}
	if _, err = apply(next); err != nil {
		t.Fatal(err)
	}
	op.Caller = "other/runner"
	if _, err = apply(next); err == nil {
		t.Fatal("wrong caller")
	}
}
