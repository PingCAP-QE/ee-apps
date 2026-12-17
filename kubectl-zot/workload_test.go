package main

import (
	"bytes"
	"context"
	"strings"
	"testing"
)

const demoUser = "ci:example/demo"

func TestProjectWorkloadMember(t *testing.T) {
	m := &memory{}
	m.cm.Data = map[string]string{key: empty}
	run := func(o options) string {
		t.Helper()
		var out bytes.Buffer
		if err := o.run(context.Background(), m, &out); err != nil {
			t.Fatal(err)
		}
		return out.String()
	}
	run(options{op: "create", name: "a"})
	run(options{op: "add", name: "a", user: "dev@example.org", role: "writer"})
	add := options{op: "add", name: "a", user: demoUser, role: "reader", dry: true, diff: true}
	before := run(options{op: "export"})
	if diff := run(add); !strings.Contains(diff, demoUser) || strings.Contains(diff, "conditions:") || run(options{op: "export"}) != before {
		t.Fatal(diff)
	}
	add.dry = false
	run(add)
	writes := m.writes
	if run(add) != "Unchanged\n" || m.writes != writes {
		t.Fatal("duplicate grant")
	}
	run(options{op: "create", name: "a/b"})
	if got := run(options{op: "members", name: "a/b"}); got != "" {
		t.Fatal("unexpected child grant", got)
	}
	add.name = "a/b"
	run(add)
	run(options{op: "set-role", name: "a", user: demoUser, role: "reader"})
	run(options{op: "set-visibility", name: "a", visibility: "public"})
	raw := run(options{op: "export"})
	if strings.Count(raw, demoUser) != 2 || strings.Contains(raw, "conditions:") || !strings.HasPrefix(raw, "http:") {
		t.Fatal(raw)
	}
	m.cm.Data[key] = raw
	if got := run(options{op: "get", name: "a"}); got != "a public\ndev@example.org\twriter\n"+demoUser+"\treader\n" {
		t.Fatal(got)
	}
	remove := options{op: "remove", name: "a", user: demoUser}
	run(remove)
	writes = m.writes
	if run(remove) != "Unchanged\n" || m.writes != writes || run(options{op: "members", name: "a"}) != "dev@example.org\twriter\n" ||
		run(options{op: "members", name: "a/b"}) != demoUser+"\treader\n" {
		t.Fatal("revocation changed another grant")
	}
	run(options{op: "delete", name: "a/b"})
	if strings.Contains(m.cm.Data[key], demoUser) {
		t.Fatal("retired grant")
	}
	for _, o := range []options{
		add,
		{op: "add", name: "missing", user: demoUser, role: "reader"},
		{op: "add", name: "a", user: demoUser, role: "admin"},
		{op: "add", name: "a", user: demoUser},
	} {
		if err := o.run(context.Background(), m, &bytes.Buffer{}); err == nil {
			t.Fatalf("accepted %+v", o)
		}
	}
}

func TestWorkloadPolicyValidation(t *testing.T) {
	const policy = `{users: [ci:example/demo], actions: [read], conditions: [{expression: "req.repository.startsWith('projects/demo/')", message: Demo project only}]}`
	doc := func(p string) string {
		return "http: {accessControl: {repositories: {projects/demo/**: {anonymousPolicy: [], policies: [" + p + "]}}}}"
	}
	for _, user := range []string{demoUser, "alice@example.org", "demo-bot"} {
		if _, err := decode(doc(strings.Replace(policy, demoUser, user, 1))); err != nil {
			t.Fatal(err)
		}
	}
	group := strings.Replace(policy, "users: ["+demoUser+"]", "groups: [example-readers]", 1)
	for _, invalid := range []string{
		"{users: [demo-bot], actions: [read, create]}",
		"{users: [demo-bot], actions: [read, delete]}",
		"{users: [demo-bot], actions: [read]}, {users: [demo-bot], actions: [read]}",
		"{groups: [pullers], actions: [read, update]}",
		"{groups: [pullers], actions: [read, create, update, delete, admin]}",
		"{groups: [pullers], actions: [read], users: [dev@example.org]}",
		group + ", " + group,
		strings.Replace(group, "read", "read, read", 1),
		strings.Replace(group, "groups:", "users: [], groups:", 1),
		strings.Replace(group, "example-readers", "example-readers, example-ci", 1),
		policy + ", " + policy,
		strings.Replace(policy, "read", "read, read", 1),
		strings.Replace(policy, "read", "read, null", 1),
		strings.Replace(policy, "conditions: [", "conditions: [null, ", 1),
		"{groups: [pullers], actions: [read], conditions: [{message: missing}]}",
		"{groups: [pullers], actions: [read], conditions: []}",
		strings.Replace(policy, demoUser, demoUser+", dev@example.org", 1),
		strings.Replace(policy, "message:", "extra: true, message:", 1),
		strings.Replace(policy, "conditions:", "groups: [example-readers], conditions:", 1),
	} {
		if _, err := decode(doc(invalid)); err == nil {
			t.Fatal("accepted", invalid)
		}
	}
}

func demoCommands(t *testing.T, m *memory) func(options) string {
	return func(o options) string {
		t.Helper()
		o.name = "demo"
		var out bytes.Buffer
		if err := o.run(context.Background(), m, &out); err != nil {
			t.Fatal(err)
		}
		return out.String()
	}
}

func TestProjectGroupAndWorkflowUsers(t *testing.T) {
	const group = "example-readers"
	const user = "ci:Example-Org/.demo"
	m := &memory{}
	m.cm.Data = map[string]string{key: empty}
	run := demoCommands(t, m)
	run(options{op: "create"})
	run(options{op: "add", user: user, role: "reader"})
	add := options{op: "add", group: group, role: "reader", dry: true, diff: true}
	if out := run(add); !strings.Contains(out, "groups:") || !strings.Contains(out, group) || m.writes != 2 {
		t.Fatal(out)
	}
	add.dry = false
	run(add)
	if run(add) != "Unchanged\n" || m.writes != 3 {
		t.Fatal("duplicate write")
	}
	run(options{op: "set-role", group: group, role: "reader"})
	run(options{op: "add", group: "example-builders", role: "reader"})
	run(options{op: "add", user: "dev@example.org", role: "writer"})
	raw := run(options{op: "export"})
	if strings.Count(raw, "groups:") != 2 || strings.Contains(raw, "conditions:") || strings.Count(raw, "users:") != 2 {
		t.Fatal(raw)
	}
	m.cm.Data[key] = raw
	if got := run(options{op: "members"}); got != user+"\treader\ngroup:"+group+"\treader\ngroup:example-builders\treader\ndev@example.org\twriter\n" {
		t.Fatal(got)
	}
	writes := m.writes
	bad := []options{
		{op: "add", user: user, group: group, role: "reader"},
		{op: "remove", user: user, group: group},
		{op: "add", role: "reader"},
		{op: "add", group: group, role: "maintainer"},
		{op: "set-role", group: group, role: "admin"},
	}
	for _, v := range []string{"*", "example-*", " leading", " ", "team?", "team[0]", "team\n"} {
		bad = append(bad, options{op: "add", group: v, role: "reader"}, options{op: "add", user: v, role: "reader"})
	}
	for _, o := range bad {
		o.name = "demo"
		if err := o.run(context.Background(), m, &bytes.Buffer{}); err == nil || m.writes != writes {
			t.Fatalf("accepted %+v", o)
		}
	}
	remove := options{op: "remove", group: group}
	run(remove)
	if run(remove) != "Unchanged\n" || strings.Contains(m.cm.Data[key], group) || !strings.Contains(m.cm.Data[key], user) {
		t.Fatal("bad group revocation")
	}
}

func TestOrdinaryProjectGroup(t *testing.T) {
	m := &memory{}
	m.cm.Data = map[string]string{key: empty}
	run := demoCommands(t, m)
	run(options{op: "create"})
	for _, group := range []string{"pullers", "example.org", "QA_team:readers", "QA Team", "group@example.org"} {
		run(options{op: "add", group: group, role: "reader"})
	}
	run(options{op: "add", user: "group@example.org", role: "writer"})
	raw := run(options{op: "export"})
	if strings.Count(raw, "groups:") != 5 || strings.Contains(raw, "conditions:") {
		t.Fatal(raw)
	}
	run(options{op: "remove", group: "group@example.org"})
	got := run(options{op: "members"})
	if !strings.Contains(got, "group:example.org\treader") || !strings.Contains(got, "group@example.org\twriter") || strings.Contains(got, "group:group@example.org") {
		t.Fatal(got)
	}
}

func TestPreserveExistingConditions(t *testing.T) {
	const raw = `http:
  accessControl:
    repositories:
      projects/demo/**:
        anonymousPolicy: []
        policies:
          - groups: [pullers]
            actions: [read]
            conditions:
              - expression: "req.repository.startsWith('projects/demo/public/')"
                message: Only public images
          - users: [ci:team/service]
            actions: [read]
            conditions:
              - expression: "has(req.claims.iss)"
                message: Issuer required
`
	m := &memory{}
	m.cm.Data = map[string]string{key: raw}
	run := demoCommands(t, m)
	if run(options{op: "export"}) != raw || strings.Count(run(options{op: "members"}), "conditional") != 2 {
		t.Fatal("conditional policies not visible")
	}
	for _, op := range []string{"add", "set-role"} {
		run(options{op: op, group: "pullers", role: "reader"})
		run(options{op: op, user: "ci:team/service", role: "reader"})
	}
	if m.writes != 0 {
		t.Fatal("repeated updates changed existing conditions")
	}
	run(options{op: "set-role", group: "pullers", role: "maintainer"})
	run(options{op: "set-role", user: "ci:team/service", role: "writer"})
	run(options{op: "add", user: "other-ci:team/service", role: "reader"})
	if got := run(options{op: "members"}); !strings.Contains(got, "group:pullers\tmaintainer\tconditional") || !strings.Contains(got, "ci:team/service\twriter\tconditional") {
		t.Fatal(got)
	}
	after := run(options{op: "export"})
	if strings.Count(after, "conditions:") != 2 || !strings.Contains(after, "has(req.claims.iss)") ||
		!strings.Contains(after, "req.repository.startsWith('projects/demo/public/')") {
		t.Fatal(after)
	}
}

func TestExactZotUsernames(t *testing.T) {
	m := &memory{}
	m.cm.Data = map[string]string{key: empty}
	run := demoCommands(t, m)
	run(options{op: "create"})
	run(options{op: "add", group: "demo-bot", role: "reader"})
	for _, name := range []string{"demo-bot", "CI-Bot", "alice", "service:builder", "team/service", "group:demo-bot", "user:group:demo-bot"} {
		add := options{op: "add", user: name, role: "reader"}
		run(add)
		if run(add) != "Unchanged\n" {
			t.Fatal("duplicate grant", name)
		}
	}
	raw := run(options{op: "export"})
	if strings.Count(raw, "users:") != 7 || strings.Count(raw, "groups:") != 1 || strings.Contains(raw, "conditions:") {
		t.Fatal(raw)
	}
	m.cm.Data[key] = raw
	run(options{op: "remove", user: "group:demo-bot"})
	run(options{op: "remove", user: "demo-bot"})
	if got := run(options{op: "members"}); got != "group:demo-bot\treader\nCI-Bot\treader\nalice\treader\nservice:builder\treader\nteam/service\treader\nuser:user:group:demo-bot\treader\n" {
		t.Fatal(got)
	}
}

func TestProjectMemberRoles(t *testing.T) {
	for _, subject := range []options{{user: "alice@example.org"}, {user: "demo-bot"}, {user: demoUser}, {group: "team"}} {
		name := subject.user
		if subject.group != "" {
			name = "group:" + subject.group
		}
		t.Run(name, func(t *testing.T) {
			m := &memory{}
			m.cm.Data = map[string]string{key: empty}
			command := demoCommands(t, m)
			run := func(op, role string) string {
				t.Helper()
				o := subject
				o.op, o.role = op, role
				return command(o)
			}
			run("create", "")
			for _, role := range []string{"reader", "writer", "maintainer"} {
				run("add", role)
				if run("add", role) != "Unchanged\n" {
					t.Fatal("duplicate grant", role)
				}
				m.cm.Data[key] = run("export", "")
				if got := run("members", ""); got != name+"\t"+role+"\n" {
					t.Fatal(got)
				}
				run("remove", "")
			}
			run("add", "reader")
			for _, role := range []string{"writer", "maintainer", "reader"} {
				run("set-role", role)
				if got := run("members", ""); got != name+"\t"+role+"\n" {
					t.Fatal(got)
				}
			}
		})
	}
}
