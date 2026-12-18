package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"strings"
	"testing"

	"sigs.k8s.io/controller-runtime/pkg/log/zap"
)

func TestValidateAgentIdentity(t *testing.T) {
	t.Parallel()

	tests := []struct {
		name         string
		workerName   string
		workerArch   string
		expectedName string
		expectedArch string
		expectErr    bool
	}{
		{
			name:         "normalizes whitespace and arch casing",
			workerName:   "  mac-mini-01  ",
			workerArch:   " ARM64 ",
			expectedName: "mac-mini-01",
			expectedArch: "arm64",
		},
		{
			name:         "allows an empty name to use the derived machine identity",
			workerName:   "   ",
			workerArch:   "amd64",
			expectedName: "",
			expectedArch: "amd64",
		},
		{
			name:       "rejects unsupported worker arch",
			workerName: "mac-mini-01",
			workerArch: "ppc64le",
			expectErr:  true,
		},
	}

	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			t.Parallel()

			gotName, gotArch, err := validateAgentIdentity(test.workerName, test.workerArch)
			if test.expectErr {
				if err == nil {
					t.Fatalf("expected validation error, got success (%q, %q)", gotName, gotArch)
				}
				return
			}
			if err != nil {
				t.Fatalf("validateAgentIdentity returned error: %v", err)
			}
			if gotName != test.expectedName {
				t.Fatalf("expected worker name %q, got %q", test.expectedName, gotName)
			}
			if gotArch != test.expectedArch {
				t.Fatalf("expected worker arch %q, got %q", test.expectedArch, gotArch)
			}
		})
	}
}

func TestParseNamespaceList(t *testing.T) {
	t.Parallel()

	if got := parseNamespaceList(""); len(got) != 0 {
		t.Fatalf("expected no namespaces, got %#v", got)
	}
	if got := parseNamespaceList(" , ,"); len(got) != 0 {
		t.Fatalf("expected no namespaces, got %#v", got)
	}

	got := parseNamespaceList(" ee-cd , tekton-pipelines ,ee-cd,,")
	want := []string{"ee-cd", "tekton-pipelines"}
	if len(got) != len(want) {
		t.Fatalf("expected %#v, got %#v", want, got)
	}
	for i := range want {
		if got[i] != want[i] {
			t.Fatalf("expected %#v, got %#v", want, got)
		}
	}
}

func TestParseLabels(t *testing.T) {
	t.Parallel()

	labels, err := parseLabels(" tibuild.pingcap.net/pool=mac-mini , arch=arm64, empty= ")
	if err != nil {
		t.Fatalf("parse labels: %v", err)
	}
	if labels["tibuild.pingcap.net/pool"] != "mac-mini" || labels["arch"] != "arm64" {
		t.Fatalf("unexpected labels: %#v", labels)
	}
	if value, ok := labels["empty"]; !ok || value != "" {
		t.Fatalf("expected empty label value, got %#v", labels)
	}

	if _, err := parseLabels("missing-equals"); err == nil {
		t.Fatal("expected an error for a label without '='")
	}
	if _, err := parseLabels("=value"); err == nil {
		t.Fatal("expected an error for an empty label key")
	}

	empty, err := parseLabels(" , ")
	if err != nil || len(empty) != 0 {
		t.Fatalf("expected no labels, got %#v (err=%v)", empty, err)
	}
}

func TestInClusterLogSeverity(t *testing.T) {
	t.Setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
	opts := logOptions()
	var buf bytes.Buffer
	opts.DestWriter = &buf
	logger := zap.New(zap.UseFlagOptions(&opts))
	logger.V(1).Info("refresh")
	logger.Info("ready")
	logger.Error(errors.New("failed"), "reconcile")
	lines := strings.Split(strings.TrimSpace(buf.String()), "\n")
	if len(lines) != 2 {
		t.Fatalf("expected info and error only, got %s", buf.String())
	}
	for i, want := range []string{"INFO", "ERROR"} {
		var record struct {
			Severity string `json:"severity"`
		}
		if err := json.Unmarshal([]byte(lines[i]), &record); err != nil || record.Severity != want {
			t.Fatalf("want %s, got %s (decode error %v)", want, lines[i], err)
		}
	}
}

func TestOutsideClusterKeepsDebugLogging(t *testing.T) {
	t.Setenv("KUBERNETES_SERVICE_HOST", "")
	opts := logOptions()
	var buf bytes.Buffer
	opts.DestWriter = &buf
	zap.New(zap.UseFlagOptions(&opts)).V(1).Info("refresh")
	if !strings.Contains(buf.String(), "refresh") {
		t.Fatal("missing debug output")
	}
}
