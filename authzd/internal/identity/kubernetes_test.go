package identity

import (
	"context"
	"encoding/json"
	"encoding/pem"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// tokenReviewServer returns a TLS server that records the request and answers
// with the given status. The verifier's own token is checked separately.
func tokenReviewServer(t *testing.T, status map[string]any) (*httptest.Server, *string) {
	t.Helper()
	var seenAuthorization string
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		seenAuthorization = r.Header.Get("Authorization")
		if r.URL.Path != "/apis/authentication.k8s.io/v1/tokenreviews" {
			t.Errorf("unexpected path %q", r.URL.Path)
		}
		var review struct {
			Spec struct {
				Token string `json:"token"`
			} `json:"spec"`
		}
		if err := json.NewDecoder(r.Body).Decode(&review); err != nil {
			t.Errorf("decode body: %v", err)
		}
		if review.Spec.Token == "" {
			t.Errorf("request carried no token")
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{"status": status})
	}))
	return server, &seenAuthorization
}

func writeFile(t *testing.T, name, content string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), name)
	if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
		t.Fatalf("write %s: %v", name, err)
	}
	return path
}

// caFor writes the test server's certificate as a PEM CA file.
func caFor(t *testing.T, server *httptest.Server) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "ca.crt")
	file, err := os.Create(path)
	if err != nil {
		t.Fatalf("create ca: %v", err)
	}
	defer file.Close()
	if err := pem.Encode(file, &pem.Block{Type: "CERTIFICATE", Bytes: server.Certificate().Raw}); err != nil {
		t.Fatalf("encode ca: %v", err)
	}
	return path
}

func TestKubernetesVerifierAcceptsAServiceAccount(t *testing.T) {
	server, seenAuthorization := tokenReviewServer(t, map[string]any{
		"authenticated": true,
		"user":          map[string]any{"username": "system:serviceaccount:ee-cd:jenkins-tidb"},
	})
	defer server.Close()

	verifier, err := NewKubernetesVerifier(KubernetesConfig{
		APIURL:          server.URL,
		TokenFile:       writeFile(t, "own-token", "own-token"),
		CAFile:          caFor(t, server),
		PrincipalPrefix: "workload:kubernetes/",
	})
	if err != nil {
		t.Fatalf("build verifier: %v", err)
	}
	principal, err := verifier.Verify(context.Background(), "caller-token")
	if err != nil {
		t.Fatalf("verify: %v", err)
	}
	if principal.Subject != "workload:kubernetes/ee-cd/jenkins-tidb" {
		t.Fatalf("subject = %q", principal.Subject)
	}
	if *seenAuthorization != "Bearer own-token" {
		t.Fatalf("TokenReview authorization = %q, want the verifier's own token", *seenAuthorization)
	}
}

func TestKubernetesVerifierRejectsAnUnauthenticatedToken(t *testing.T) {
	server, _ := tokenReviewServer(t, map[string]any{"authenticated": false})
	defer server.Close()

	verifier, err := NewKubernetesVerifier(KubernetesConfig{
		APIURL:          server.URL,
		TokenFile:       writeFile(t, "own-token", "own-token"),
		CAFile:          caFor(t, server),
		PrincipalPrefix: "workload:kubernetes/",
	})
	if err != nil {
		t.Fatalf("build verifier: %v", err)
	}
	if _, err := verifier.Verify(context.Background(), "bad"); err == nil {
		t.Fatal("an unauthenticated token was accepted")
	}
}

func TestKubernetesVerifierRejectsNonServiceAccountIdentities(t *testing.T) {
	server, _ := tokenReviewServer(t, map[string]any{
		"authenticated": true,
		"user":          map[string]any{"username": "system:node:gke-node-1"},
	})
	defer server.Close()

	verifier, err := NewKubernetesVerifier(KubernetesConfig{
		APIURL:          server.URL,
		TokenFile:       writeFile(t, "own-token", "own-token"),
		CAFile:          caFor(t, server),
		PrincipalPrefix: "workload:kubernetes/",
	})
	if err != nil {
		t.Fatalf("build verifier: %v", err)
	}
	_, err = verifier.Verify(context.Background(), "token")
	if err == nil || !strings.Contains(err.Error(), "not a service account") {
		t.Fatalf("err = %v, want a non-service-account rejection", err)
	}
}

func TestKubernetesVerifierRequiresAWorkloadPrefix(t *testing.T) {
	_, err := NewKubernetesVerifier(KubernetesConfig{
		APIURL:          "https://kubernetes.default.svc",
		TokenFile:       "/nonexistent",
		CAFile:          "/nonexistent",
		PrincipalPrefix: "user:",
	})
	if err == nil {
		t.Fatal("a non-workload prefix was accepted")
	}
}
