package handler

import (
	"context"
	"os"
	"path/filepath"
	"testing"
)

// TestWithServiceAccountTokenUsesTheConfiguredFile pins the wiring that makes
// the audience binding work: the token comes from the path the deployment
// configures (a projected token with the audience TiBuild requires), not from
// the kubelet's default mount.
func TestWithServiceAccountTokenUsesTheConfiguredFile(t *testing.T) {
	const token = "eyJhbGciOiJSUzI1NiJ9.payload.signature"
	path := filepath.Join(t.TempDir(), "token")
	if err := os.WriteFile(path, []byte(token+"\n"), 0o600); err != nil {
		t.Fatalf("write token: %v", err)
	}

	ctx := withServiceAccountToken(context.Background(), path)
	header, ok := serviceAccountAuthorization(ctx)
	if !ok {
		t.Fatal("no Authorization header although the token file exists")
	}
	if want := "Bearer " + token; header != want {
		t.Fatalf("header = %q, want %q", header, want)
	}
}
