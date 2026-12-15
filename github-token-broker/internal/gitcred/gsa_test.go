package gitcred

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"
)

func TestGSACredentialNeverTouchesDiskCache(t *testing.T) {
	requests := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		requests++
		json.NewEncoder(w).Encode(map[string]string{"token": "source-test-credential", "source": "gsa"})
	}))
	defer server.Close()
	dir := t.TempDir()
	proof := filepath.Join(dir, "proof")
	os.WriteFile(proof, []byte("caller-proof"), 0600)
	helper, err := New(Config{BrokerURL: server.URL, TokenFile: proof, CacheDir: filepath.Join(dir, "cache"), StateFile: filepath.Join(dir, "source")})
	if err != nil {
		t.Fatal(err)
	}
	for range 2 {
		result, err := helper.Get(context.Background(), Request{Protocol: "https", Host: "github.com", Path: "org/private.git"})
		if err != nil || result.Password != "source-test-credential" {
			t.Fatalf("credential helper failed: %v", err)
		}
	}
	files, err := os.ReadDir(filepath.Join(dir, "cache"))
	if err != nil || len(files) != 0 || requests != 2 || helper.AuthMode() != ModeGSA {
		t.Fatal("GSA credential was cached or source was lost")
	}
}
