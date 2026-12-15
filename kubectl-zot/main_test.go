package main

import (
	"bytes"
	"context"
	"fmt"
	core "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	meta "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"strings"
	"testing"
)

const empty = "http: {accessControl: {repositories: {}}}"

type memory struct {
	cm       core.ConfigMap
	writes   int
	conflict bool
}

func (m *memory) Get(_ context.Context, n string, _ meta.GetOptions) (*core.ConfigMap, error) {
	if n != cmName {
		return nil, fmt.Errorf("unexpected configmap")
	}
	return m.cm.DeepCopy(), nil
}
func (m *memory) Update(_ context.Context, c *core.ConfigMap, _ meta.UpdateOptions) (*core.ConfigMap, error) {
	m.writes++
	if c.ResourceVersion != m.cm.ResourceVersion {
		return nil, fmt.Errorf("missing version")
	}
	if m.conflict {
		m.conflict = false
		m.cm.ResourceVersion = "2"
		m.cm.Data[key] = strings.Replace(empty, "{}", "{projects/other/**: {policies: [], anonymousPolicy: []}}", 1)
		return nil, apierrors.NewConflict(schema.GroupResource{Resource: "configmaps"}, cmName, fmt.Errorf("conflict"))
	}
	m.cm = *c
	return c, nil
}
func TestLifecycle(t *testing.T) {
	m := &memory{conflict: true}
	m.cm.ResourceVersion = "1"
	m.cm.Data = map[string]string{key: empty, "keep": "ok"}
	run := func(o options) string {
		t.Helper()
		o.name = "demo"
		o.user = "a@example.org"
		var b bytes.Buffer
		if err := o.run(context.Background(), m, &b); err != nil {
			t.Fatal(err)
		}
		return b.String()
	}
	if !strings.Contains(run(options{op: "create", dry: true}), "projects/demo/**") || m.writes != 0 {
		t.Fatal("dry run")
	}
	run(options{op: "create"})
	if m.writes != 2 || !strings.Contains(run(options{op: "projects"}), "other") || m.cm.Data["keep"] != "ok" {
		t.Fatal("lost concurrent changes")
	}
	run(options{op: "add", role: "reader"})
	run(options{op: "add", role: "reader"})
	if m.writes != 3 {
		t.Fatal("duplicate write")
	}
	run(options{op: "set-role", role: "maintainer"})
	run(options{op: "set-visibility", visibility: "public"})
	if out := run(options{op: "get"}); !strings.Contains(out, "maintainer") || !strings.Contains(out, "public") {
		t.Fatal(out)
	}
	run(options{op: "remove"})
	run(options{op: "delete"})
	if !strings.Contains(run(options{op: "get"}), "retired") || strings.Contains(m.cm.Data[key], "example.org") {
		t.Fatal("unsafe deletion")
	}
}
func TestInvalid(t *testing.T) {
	for _, n := range []string{"*", "", "UPPER", "invalid-", "/a", "a/", "a//b", "a/../b", "a/*", "a/B"} {
		if validName(n) {
			t.Fatal(n)
		}
	}
	for _, raw := range []string{empty + "\n---\n{}", empty + "\nstorage: {}", strings.Replace(empty, "{}", "{personal/**: {policies: []}}", 1)} {
		if _, err := decode(raw); err == nil {
			t.Fatal(raw)
		}
	}
}

func TestNestedProjectsAndLegacyTombstones(t *testing.T) {
	m := &memory{}
	m.cm.Data = map[string]string{key: "http: {accessControl: {repositories: {old/**: {policies: []}}}}"}
	for _, name := range []string{"a", "a/b", "mirrors"} {
		for _, o := range []options{{op: "create", name: name}, {op: "add", name: name, user: name + "@example.org", role: "writer"}} {
			if err := o.run(context.Background(), m, &bytes.Buffer{}); err != nil {
				t.Fatal(err)
			}
		}
	}
	if err := (options{op: "delete", name: "a"}).run(context.Background(), m, &bytes.Buffer{}); err != nil {
		t.Fatal(err)
	}
	d, err := decode(m.cm.Data[key])
	if err != nil {
		t.Fatal(err)
	}
	repos := d.HTTP.Access.Repos
	if !repos["old/**"].retired() || !repos["projects/a/**"].retired() || repos["projects/a/b/**"].retired() || len(repos) != 4 {
		t.Fatalf("unexpected project rules: %+v", repos)
	}
	var out bytes.Buffer
	if err := (options{op: "get", name: "a/b"}).run(context.Background(), m, &out); err != nil || !strings.Contains(out.String(), "writer") {
		t.Fatalf("nested lookup: %s %v", &out, err)
	}
	for _, raw := range []string{
		"http: {accessControl: {repositories: {old/**: {policies: [], anonymousPolicy: []}}}}",
		"http: {accessControl: {repositories: {projects/**: {policies: []}}}}",
		"http: {accessControl: {repositories: {projects/a/../b/**: {policies: []}}}}",
	} {
		if _, err := decode(raw); err == nil {
			t.Fatalf("accepted unsafe ACL: %s", raw)
		}
	}
}
