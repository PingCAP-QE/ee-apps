package config

import (
	"os"
	"strings"
	"testing"
)

func TestLastGoodPolicy(t *testing.T) {
	f := writeConfig(t, minimalConfig)
	s, err := NewStore(f, nil)
	if err != nil {
		t.Fatal(err)
	}
	first := s.Snapshot()
	if first.Digest == "" || first.LoadedAt.IsZero() || first.Failure != "" || first.Config != s.Current() {
		t.Fatal("missing observation")
	}
	for _, tt := range []struct{ content, failure string }{{"bad: [redacted", "invalid"}, {"", "unreadable"}, {minimalConfig, ""}} {
		if tt.content == "" {
			os.Remove(f)
		} else if err := os.WriteFile(f, []byte(tt.content), 0600); err != nil {
			t.Fatal(err)
		}
		err = s.Reload()
		now := s.Snapshot()
		if (err == nil) != (tt.failure == "") || now.Failure != tt.failure || now.Digest != first.Digest || now.AttemptedAt.Before(first.LoadedAt) {
			t.Fatal("invalid load metadata", tt.failure)
		}
		if tt.failure != "" && (s.Current() != first.Config || now.LoadedAt != first.LoadedAt) {
			t.Fatal("lost last good version")
		}
	}
	os.WriteFile(f, []byte(strings.ReplaceAll(minimalConfig, "contents: read", "contents: write")), 0600)
	if s.Reload() != nil || s.Snapshot().Digest == first.Digest {
		t.Fatal("missed change")
	}
}
