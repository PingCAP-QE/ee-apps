package handler

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"

	tokenpkg "github.com/PingCAP-QE/ee-apps/chatops-lark/pkg/token"
)

func TestRunCommandHotfixBumpTidbxTagPresentsItsServiceAccountToken(t *testing.T) {
	const token = "eyJhbGciOiJSUzI1NiJ9.payload.signature"
	var gotAuth string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotAuth = r.Header.Get("Authorization")
		if r.URL.Path != "/bump-tag-for-tidbx" {
			t.Errorf("path = %q, want /bump-tag-for-tidbx", r.URL.Path)
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]string{
			"repo": "pingcap/tidb", "commit": "abc1234def567890abc1234def567890abc12345", "tag": "v8.5.0-hotfix",
		})
	}))
	defer server.Close()

	path := filepath.Join(t.TempDir(), "token")
	if err := os.WriteFile(path, []byte(token), 0o600); err != nil {
		t.Fatalf("write token: %v", err)
	}

	runtime := &hotfixRuntimeConfig{APIURL: server.URL, ActorEmail: "user@example.com"}
	ctx := context.WithValue(context.Background(), hotfixCfgKey, runtime)
	ctx = context.WithValue(ctx, ctxKeyServiceAccountToken, tokenpkg.NewSource(path))

	if _, err := runCommandHotfixBumpTidbxTag(ctx, []string{
		"--repo", "pingcap/tidb", "--commit", "abc1234def567890abc1234def567890abc12345",
	}); err != nil {
		t.Fatalf("runCommandHotfixBumpTidbxTag() error = %v", err)
	}
	if want := "Bearer " + token; gotAuth != want {
		t.Fatalf("Authorization = %q, want %q", gotAuth, want)
	}
}
