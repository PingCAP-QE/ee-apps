package logserver

import (
	"crypto/ed25519"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	api "github.com/PingCAP-QE/ee-apps/mac-builder-operator/api/v1alpha1"
	"github.com/PingCAP-QE/ee-apps/mac-builder-operator/internal/logauth"
)

func TestLogAccessTracksLiveAssignment(t *testing.T) {
	scheme := runtime.NewScheme()
	if err := api.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	const uid = "build-uid"
	const ns = "ee-cd"
	const name = "build"
	const base = "/v1/logs/ee-cd/build"
	worker := "worker-1"
	build := &api.MacBuild{
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: ns, UID: uid},
		Status: api.MacBuildStatus{
			Phase:      api.PhaseBuilding,
			WorkerID:   &worker,
			Assignment: &api.MacBuildAssignment{AgentName: worker, Attempt: 2},
		},
	}
	client := fake.NewClientBuilder().WithScheme(scheme).WithObjects(build).Build()
	var grants []logauth.Grant
	signer := func(agent string, reads ...string) logauth.Signer {
		pub, key, err := ed25519.GenerateKey(rand.Reader)
		if err != nil {
			t.Fatal(err)
		}
		grants = append(grants, logauth.Grant{Key: pub, Namespace: ns, Agent: agent, ReadUIDs: reads})
		return logauth.Signer{Key: key, UID: uid, Attempt: 2}
	}
	writer := signer(worker)
	other := signer("other")
	reader := signer("", uid)
	wrongReader := signer("", "other-uid")
	data, err := json.Marshal(grants)
	if err != nil {
		t.Fatal(err)
	}
	file := filepath.Join(t.TempDir(), "policy.json")
	if err := os.WriteFile(file, data, 0600); err != nil {
		t.Fatal(err)
	}
	store := NewStore(t.TempDir())
	handler := New(Config{Store: store, Authorize: Authorize(file, client)}).Handler()
	check := func(s logauth.Signer, method, path string, want int) string {
		t.Helper()
		req := httptest.NewRequest(method, path, strings.NewReader("hello"))
		if method == http.MethodPut {
			digest := sha256.Sum256([]byte("hello"))
			req.Header.Set("X-Chunk-SHA256", hex.EncodeToString(digest[:]))
		}
		if err := s.Sign(req, time.Now()); err != nil {
			t.Fatal(err)
		}
		rec := httptest.NewRecorder()
		handler.ServeHTTP(rec, req)
		if rec.Code != want {
			t.Fatalf("%s %s got %d, want %d: %s", method, path, rec.Code, want, rec.Body.String())
		}
		return rec.Body.String()
	}
	proof := httptest.NewRequest(http.MethodGet, base, nil)
	if err := reader.Sign(proof, time.Now()); err != nil {
		t.Fatal(err)
	}
	for _, want := range []int{404, 401} {
		rec := httptest.NewRecorder()
		handler.ServeHTTP(rec, proof)
		if rec.Code != want {
			t.Errorf("one-use proof: got %d, want %d", rec.Code, want)
		}
	}
	put := base + "?offset=0"
	check(writer, "PUT", put, 200)
	check(writer, "PUT", put, 200)
	check(other, "PUT", base+"?offset=5", 403)
	check(reader, "PUT", base+"?offset=5", 403)
	check(reader, "POST", base+"/finalize", 403)
	check(writer, "GET", base+"/meta", 403)
	check(wrongReader, "GET", base+"?follow=true", 403)
	check(reader, "GET", "/v1/logs/other/build", 403)
	check(reader, "GET", base+"/meta", 200)
	if text := check(reader, "GET", base, 200); text != "hello" {
		t.Fatalf("log was modified: %q", text)
	}
	stale := writer
	stale.Attempt--
	check(stale, "POST", base+"/finalize", 403)
	stale = writer
	stale.UID = "replaced"
	check(stale, "PUT", put, 403)
	if meta := check(reader, "GET", base+"/meta", 200); !strings.Contains(meta, `"complete":false`) {
		t.Fatal(meta)
	}
	check(writer, "POST", base+"/finalize", 200)
	check(reader, "GET", base+"?follow=true", 200)
	build.Status.Phase = api.PhaseSucceeded
	if err := client.Update(t.Context(), build); err != nil {
		t.Fatal(err)
	}
	check(writer, "PUT", put, 403)
	check(reader, "GET", base, 200)
	// Revoking the reader in the mounted policy must apply without restarting.
	data, err = json.Marshal(grants[:2])
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(file, data, 0600); err != nil {
		t.Fatal(err)
	}
	check(reader, "GET", base, 401)
}
