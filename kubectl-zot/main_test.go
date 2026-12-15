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
		m.cm.Data[key] = strings.Replace(empty, "{}", "{other/**: {policies: [], anonymousPolicy: []}}", 1)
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
	if !strings.Contains(run(options{op: "create", dry: true}), "demo/**") || m.writes != 0 {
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
	for _, n := range []string{"personal", "mirrors", "ttl-1h", "*", "a/b", "", "UPPER", "invalid-"} {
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
