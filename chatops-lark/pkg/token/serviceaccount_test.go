package token

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func writeToken(t *testing.T, value string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "token")
	if err := os.WriteFile(path, []byte(value), 0o600); err != nil {
		t.Fatalf("write token: %v", err)
	}
	return path
}

func TestBearerPrefixesAndTrimsTheToken(t *testing.T) {
	path := writeToken(t, "  eyJhbGciOiJSUzI1NiJ9.payload.signature\n")
	header, err := NewSource(path).Bearer()
	if err != nil {
		t.Fatalf("Bearer() error = %v", err)
	}
	const want = "Bearer eyJhbGciOiJSUzI1NiJ9.payload.signature"
	if header != want {
		t.Fatalf("Bearer() = %q, want %q", header, want)
	}
}

func TestBearerRejectsAnEmptyFile(t *testing.T) {
	path := writeToken(t, " \n\t ")
	if _, err := NewSource(path).Bearer(); err == nil {
		t.Fatal("Bearer() accepted an empty token")
	}
}

func TestBearerReportsAMissingFile(t *testing.T) {
	_, err := NewSource(filepath.Join(t.TempDir(), "absent")).Bearer()
	if err == nil {
		t.Fatal("Bearer() accepted a missing token file")
	}
	if !strings.Contains(err.Error(), "read service account token") {
		t.Fatalf("error = %v, want it to name the file", err)
	}
}

func TestNewSourceDefaultsToTheProjectedPath(t *testing.T) {
	if got := NewSource("").Path(); got != DefaultPath {
		t.Fatalf("NewSource(\"\").Path() = %q, want %q", got, DefaultPath)
	}
}
