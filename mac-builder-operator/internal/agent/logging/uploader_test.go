package logging

import (
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/PingCAP-QE/ee-apps/mac-builder-operator/internal/logauth"
	"k8s.io/client-go/rest"

	"github.com/PingCAP-QE/ee-apps/mac-builder-operator/internal/logserver"
)

func TestUploaderUploadsAndFinalizes(t *testing.T) {
	t.Parallel()

	log, err := NewBuildLog(t.TempDir(), "ee-cd", "macbuild-abc", 1024*1024)
	if err != nil {
		t.Fatalf("new log: %v", err)
	}
	if _, err := log.CommandWriter().Write([]byte("hello\n")); err != nil {
		t.Fatalf("write: %v", err)
	}
	if err := log.Close(); err != nil {
		t.Fatalf("close: %v", err)
	}

	store := logserver.NewStore(t.TempDir())
	server := logserver.New(logserver.Config{
		Authorize: func(_ *http.Request, _, name string) (string, int) { return name, 200 },
		Store:     store, MaxBuildBytes: 1024 * 1024,
	})
	ts := httptest.NewServer(server.Handler())
	defer ts.Close()

	uploader := &Uploader{
		Log:    log,
		Client: ts.Client(),
		URL:    ts.URL + "/v1/logs/ee-cd/macbuild-abc",
	}
	meta, err := uploader.Finalize(context.Background())
	if err != nil {
		t.Fatalf("finalize: %v", err)
	}
	if !meta.Complete || meta.Size == 0 {
		t.Fatalf("unexpected finalize meta: %#v", meta)
	}

	resp, err := http.Get(ts.URL + "/v1/logs/ee-cd/macbuild-abc")
	if err != nil {
		t.Fatalf("get log: %v", err)
	}
	defer func() { _ = resp.Body.Close() }()
	body, _ := io.ReadAll(resp.Body)
	if !strings.Contains(string(body), "hello") {
		t.Fatalf("unexpected remote log: %s", body)
	}
}

func TestNewUploaderBuildsServiceProxyURL(t *testing.T) {
	t.Parallel()

	uploader, err := NewUploader(
		&rest.Config{Host: "https://api.example.com/"},
		"ee-cd", "mac-builder-operator-logs", 8080,
		"ee-cd", "macbuild-abc",
		&Log{path: "/tmp/does-not-matter.log"}, logauth.Signer{UID: "uid", Attempt: 1},
	)
	if err != nil {
		t.Fatalf("new uploader: %v", err)
	}
	want := "https://api.example.com/api/v1/namespaces/ee-cd/services/http:mac-builder-operator-logs:8080/proxy/v1/logs/ee-cd/macbuild-abc"
	if uploader.URL != want {
		t.Fatalf("unexpected uploader URL:\nwant %s\n got %s", want, uploader.URL)
	}
}

func TestUploaderRunUploads(t *testing.T) {
	t.Parallel()

	log, err := NewBuildLog(t.TempDir(), "ee-cd", "macbuild-abc", 1024*1024)
	if err != nil {
		t.Fatalf("new log: %v", err)
	}
	if _, err := log.CommandWriter().Write([]byte("hello\n")); err != nil {
		t.Fatalf("write: %v", err)
	}
	if err := log.Close(); err != nil {
		t.Fatalf("close: %v", err)
	}

	store := logserver.NewStore(t.TempDir())
	ts := httptest.NewServer(logserver.New(logserver.Config{
		Authorize: func(_ *http.Request, _, name string) (string, int) { return name, 200 },
		Store:     store, MaxBuildBytes: 1024 * 1024,
	}).Handler())
	defer ts.Close()

	uploader := &Uploader{
		Log:      log,
		Client:   ts.Client(),
		URL:      ts.URL + "/v1/logs/ee-cd/macbuild-abc",
		Interval: 10 * time.Millisecond,
	}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- uploader.Run(ctx) }()

	deadline := time.Now().Add(2 * time.Second)
	for {
		resp, getErr := http.Get(ts.URL + "/v1/logs/ee-cd/macbuild-abc")
		if getErr == nil {
			body, _ := io.ReadAll(resp.Body)
			_ = resp.Body.Close()
			if strings.Contains(string(body), "hello") {
				break
			}
		}
		if time.Now().After(deadline) {
			t.Fatal("uploader did not upload the log within 2s")
		}
		time.Sleep(20 * time.Millisecond)
	}
	cancel()
	select {
	case err := <-done:
		if err != nil {
			t.Fatalf("uploader run: %v", err)
		}
	case <-time.After(time.Second):
		t.Fatal("uploader did not stop after cancellation")
	}

	// The log survives: a retry continues from the reported size instead of
	// deleting the previous attempt.
	resp, err := http.Get(ts.URL + "/v1/logs/ee-cd/macbuild-abc")
	if err != nil {
		t.Fatalf("get after run: %v", err)
	}
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("expected the uploaded log to exist, got %d", resp.StatusCode)
	}
}

func TestUploaderReportsServerErrors(t *testing.T) {
	t.Parallel()

	log, err := NewBuildLog(t.TempDir(), "ee-cd", "macbuild-abc", 1024*1024)
	if err != nil {
		t.Fatalf("new log: %v", err)
	}
	if _, err := log.CommandWriter().Write([]byte("hello\n")); err != nil {
		t.Fatalf("write: %v", err)
	}
	if err := log.Close(); err != nil {
		t.Fatalf("close: %v", err)
	}

	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		http.Error(w, "boom", http.StatusInternalServerError)
	}))
	defer ts.Close()

	uploader := &Uploader{Log: log, Client: ts.Client(), URL: ts.URL + "/v1/logs/ee-cd/macbuild-abc"}
	if _, err := uploader.Finalize(context.Background()); err == nil {
		t.Fatal("expected finalize to fail when the server returns 500")
	}
}

func TestServiceProxySignsBothUploadOperations(t *testing.T) {
	public, key, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	policy := filepath.Join(t.TempDir(), "policy.json")
	data, err := json.Marshal([]logauth.Grant{{Key: public, Agent: "worker", Namespace: "ee-cd"}})
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(policy, data, 0600); err != nil {
		t.Fatal(err)
	}
	keys, err := logauth.LoadKeys(policy)
	if err != nil {
		t.Fatal(err)
	}
	server := logserver.New(logserver.Config{
		Store: logserver.NewStore(t.TempDir()),
		Authorize: func(r *http.Request, _, name string) (string, int) {
			_, uid, attempt, verifyErr := keys.Verify(r, time.Now())
			if verifyErr != nil || uid != "uid" || attempt != 2 {
				return "", 401
			}
			return name, 200
		},
	})
	ts := httptest.NewServer(http.StripPrefix("/api/v1/namespaces/infra/services/http:logs:8080/proxy", server.Handler()))
	defer ts.Close()
	log, err := NewBuildLog(t.TempDir(), "ee-cd", "build", 1024)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := log.CommandWriter().Write([]byte("hello")); err != nil {
		t.Fatal(err)
	}
	if err := log.Close(); err != nil {
		t.Fatal(err)
	}
	uploader, err := NewUploader(&rest.Config{Host: ts.URL}, "infra", "logs", 8080, "ee-cd", "build", log, logauth.Signer{Key: key, UID: "uid", Attempt: 2})
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(t.Context(), 2*time.Second)
	defer cancel()
	meta, err := uploader.Finalize(ctx)
	if err != nil || !meta.Complete {
		t.Fatalf("signed upload failed: %+v %v", meta, err)
	}
}
