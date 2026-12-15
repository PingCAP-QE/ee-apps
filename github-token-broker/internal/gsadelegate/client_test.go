package gsadelegate

import (
	"context"
	"encoding/json"
	"encoding/pem"
	"errors"
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/config"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestTLSDelegationProofAndFailures(t *testing.T) {
	status := 200
	redirect := ""
	source := "gsa"
	hits := 0
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits++
		if r.Header.Get("Authorization") != "Bearer relay-proof" || r.Header.Get("X-GSA-Caller-Token") != "original-proof" || r.URL.Path != "/v1/source-credential" {
			t.Error("wrong authenticated delegation")
		}
		var body map[string]string
		json.NewDecoder(r.Body).Decode(&body)
		if body["repo"] != "org/private" {
			t.Error("wrong repository")
		}
		if redirect != "" {
			http.Redirect(w, r, redirect, 302)
			return
		}
		w.WriteHeader(status)
		json.NewEncoder(w).Encode(map[string]string{"source": source, "token": "private-credential"})
	}))
	defer server.Close()
	dir := t.TempDir()
	ca := filepath.Join(dir, "ca.pem")
	proof := filepath.Join(dir, "token")
	os.WriteFile(ca, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: server.Certificate().Raw}), 0600)
	os.WriteFile(proof, []byte("relay-proof"), 0600)
	cfg := config.GSA{URL: server.URL, CAFile: ca}
	call := func() (string, error) {
		return (Client{}).Exchange(context.Background(), cfg, proof, "original-proof", "org/private")
	}
	token, err := call()
	if err != nil || token != "private-credential" {
		t.Fatalf("TLS delegation failed: %v", err)
	}
	status = 403
	token, err = call()
	if token != "" || !errors.Is(err, ErrDenied) || strings.Contains(err.Error(), "private-credential") {
		t.Fatal("unsafe denial")
	}
	status = 503
	_, err = call()
	if !errors.Is(err, ErrUnavailable) {
		t.Fatal("outage not propagated")
	}
	status = 200
	source = "app"
	_, err = call()
	if err == nil {
		t.Fatal("invalid provider accepted")
	}
	source = "gsa"
	leaked := false
	dest := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { leaked = true }))
	defer dest.Close()
	redirect = dest.URL
	_, err = call()
	if err == nil || leaked {
		t.Fatal("redirect forwarded caller credentials")
	}
	before := hits
	if _, err = (Client{}).Exchange(context.Background(), cfg, proof, "", "org/private"); err == nil || hits != before {
		t.Fatal("empty caller proof reached GSA")
	}
}
