package credentials

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestTokenReviewChecksActualCallerProof(t *testing.T) {
	username := "system:serviceaccount:ee-cd:gsa-checkout"
	authenticated := true
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer reviewer-proof" || r.URL.Path != "/apis/authentication.k8s.io/v1/tokenreviews" {
			t.Error("incorrect TokenReview authentication")
		}
		var body struct {
			Spec struct {
				Token string `json:"token"`
			} `json:"spec"`
		}
		json.NewDecoder(r.Body).Decode(&body)
		if body.Spec.Token != "caller-proof" {
			t.Error("caller proof not reviewed")
		}
		json.NewEncoder(w).Encode(map[string]any{"status": map[string]any{"authenticated": authenticated, "user": map[string]string{"username": username}}})
	}))
	defer server.Close()
	proof := filepath.Join(t.TempDir(), "proof")
	os.WriteFile(proof, []byte("reviewer-proof"), 0600)
	reviewer := &KubernetesReviewer{URL: server.URL, TokenFile: proof, Client: server.Client()}
	caller, err := reviewer.Review(context.Background(), "caller-proof")
	if err != nil || caller != (Identity{"ee-cd", "gsa-checkout"}) {
		t.Fatal("valid proof not accepted")
	}
	username = "untrusted-user"
	if _, err = reviewer.Review(context.Background(), "caller-proof"); err == nil {
		t.Fatal("non-SA identity accepted")
	}
	authenticated = false
	if _, err = reviewer.Review(context.Background(), "caller-proof"); err == nil {
		t.Fatal("unauthenticated proof accepted")
	}
}

func TestTokenReviewDependencyFailuresReturn503(t *testing.T) {
	for _, tc := range []struct {
		name       string
		status     int
		body       string
		failCaller bool
		want       int
	}{
		{"apiserver unavailable", 503, `private-upstream-detail`, false, 503},
		{"apiserver limited", 429, `{}`, false, 503},
		{"reviewer RBAC denied", 403, `{}`, false, 503},
		{"invalid dependency response", 200, `{`, false, 503},
		{"review error", 200, `{"status":{"error":"private-upstream-detail"}}`, false, 503},
		{"caller review unavailable", 503, `{}`, true, 503},
		{"invalid caller proof", 200, `{"status":{"authenticated":false}}`, true, 403},
		{"invalid relay proof", 200, `{"status":{"authenticated":false}}`, false, 401},
	} {
		t.Run(tc.name, func(t *testing.T) {
			calls := 0
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				calls++
				if tc.failCaller && calls == 1 {
					w.Write([]byte(`{"status":{"authenticated":true,"user":{"username":"system:serviceaccount:broker:relay"}}}`))
					return
				}
				w.WriteHeader(tc.status)
				w.Write([]byte(tc.body))
			}))
			defer server.Close()
			dir := t.TempDir()
			proof := filepath.Join(dir, "reviewer-token")
			if err := os.WriteFile(proof, []byte("reviewer-proof"), 0600); err != nil {
				t.Fatal(err)
			}
			policy := filepath.Join(dir, "policy.json")
			writeJSON(t, policy, Policy{Relay: Identity{"broker", "relay"}, Callers: []Identity{{"ee-cd", "gsa-checkout"}}})
			handler := NewHandler(Options{PolicyFile: policy, Reviewer: &KubernetesReviewer{URL: server.URL, TokenFile: proof, Client: server.Client()}})
			req := httptest.NewRequest("POST", "/v1/source-credential", strings.NewReader(`{"repo":"org/private"}`))
			req.Header.Set("Authorization", "Bearer relay-proof")
			req.Header.Set("X-GSA-Caller-Token", "caller-proof")
			response := httptest.NewRecorder()
			handler.ServeHTTP(response, req)
			if response.Code != tc.want {
				t.Fatalf("status = %d, want %d", response.Code, tc.want)
			}
			if strings.Contains(response.Body.String(), "private-upstream-detail") {
				t.Fatal("dependency response exposed")
			}
		})
	}
}

func TestManagementSubjectDoesNotBroadenSourceCallerIdentity(t *testing.T) {
	for _, subject := range []string{"security-operator@example.com", "system:serviceaccount:ops:registration-client", "system:anonymous", "", "invalid subject"} {
		t.Run(subject, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				json.NewEncoder(w).Encode(map[string]any{"status": map[string]any{"authenticated": true, "user": map[string]string{"username": subject}}})
			}))
			defer server.Close()
			token := filepath.Join(t.TempDir(), "reviewer-token")
			if err := os.WriteFile(token, []byte("reviewer-proof"), 0600); err != nil {
				t.Fatal(err)
			}
			reviewer := &KubernetesReviewer{URL: server.URL, TokenFile: token, Client: server.Client()}
			got, err := reviewer.ReviewSubject(context.Background(), "caller-proof")
			valid := subject == "security-operator@example.com" || strings.HasPrefix(subject, "system:serviceaccount:")
			if (err == nil) != valid || (valid && got != subject) {
				t.Fatal("management subject authentication changed")
			}
			_, err = reviewer.Review(context.Background(), "caller-proof")
			if (err == nil) != strings.HasPrefix(subject, "system:serviceaccount:") {
				t.Fatal("source endpoint accepted a human identity")
			}
		})
	}
}
