package credentials

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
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
