package openfga

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/PingCAP-QE/ee-apps/authzd/internal/relationships"
	fga "github.com/openfga/go-sdk"
)

const testULID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"

func TestCheckerPinsModelAndRequestsHigherConsistency(t *testing.T) {
	var request map[string]any
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost || !strings.HasSuffix(r.URL.Path, "/stores/"+testULID+"/check") {
			t.Errorf("unexpected OpenFGA request: %s %s", r.Method, r.URL.Path)
		}
		if err := json.NewDecoder(r.Body).Decode(&request); err != nil {
			t.Errorf("decode check request: %v", err)
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"allowed":true}`))
	}))
	defer server.Close()

	checker, err := NewChecker(Config{APIURL: server.URL, StoreID: testULID, ModelID: testULID})
	if err != nil {
		t.Fatalf("NewChecker() error = %v", err)
	}
	allowed, err := checker.Check(context.Background(), "user:issuer|sub", "devbuild:17", "can_rerun", true,
		relationships.Tuple{User: "user:issuer|sub", Relation: "member", Object: "team:google-workspace/example.com"})
	if err != nil || !allowed {
		t.Fatalf("Check() = (%t, %v), want allow", allowed, err)
	}
	if request["authorization_model_id"] != testULID || request["consistency"] != string(fga.CONSISTENCYPREFERENCE_HIGHER_CONSISTENCY) {
		t.Fatalf("model/consistency = %v/%v", request["authorization_model_id"], request["consistency"])
	}
	tuples := request["contextual_tuples"].(map[string]any)["tuple_keys"].([]any)
	entry := tuples[0].(map[string]any)
	if len(tuples) != 1 || entry["user"] != "user:issuer|sub" || entry["relation"] != "member" || entry["object"] != "team:google-workspace/example.com" {
		t.Fatalf("unexpected contextual tuples: %v", tuples)
	}
	if checker.ModelID() != testULID {
		t.Fatalf("ModelID() = %q", checker.ModelID())
	}
}

func TestCheckerReturnsDenyAndPropagatesBackendFailure(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"allowed":false}`))
	}))
	checker, err := NewChecker(Config{APIURL: server.URL, StoreID: testULID, ModelID: testULID})
	if err != nil {
		t.Fatal(err)
	}
	allowed, err := checker.Check(context.Background(), "user:x", "capability:rerun", "invoke", false)
	if err != nil || allowed {
		t.Fatalf("Check() = (%t, %v), want deny", allowed, err)
	}
	server.Close()
	if _, err := checker.Check(context.Background(), "user:x", "capability:rerun", "invoke", false); err == nil {
		t.Fatal("Check() succeeded after backend closed")
	}
}

func TestCheckerRequiresPinnedStoreAndModel(t *testing.T) {
	if _, err := NewChecker(Config{APIURL: "http://localhost"}); err == nil {
		t.Fatal("NewChecker() accepted missing store/model IDs")
	}
}

func TestCheckerRejectsInvalidAPIURLAndHandlesNilReceiver(t *testing.T) {
	for _, raw := range []string{"file:///tmp/fga", "https://user:pass@fga.example", "https://fga.example?token=secret"} {
		if _, err := NewChecker(Config{APIURL: raw, StoreID: testULID, ModelID: testULID}); err == nil {
			t.Errorf("NewChecker() accepted API URL %q", raw)
		}
	}
	var checker *Checker
	if _, err := checker.Check(context.Background(), "user:x", "object:1", "read", false); err == nil {
		t.Fatal("nil Checker.Check() succeeded")
	}
	if checker.ModelID() != "" {
		t.Fatal("nil Checker returned a model ID")
	}
}

func TestCheckerRetriesTransientBackendFailureOnlyWithinBound(t *testing.T) {
	var attempts atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		if attempts.Add(1) < 3 {
			http.Error(w, `{"code":"internal_error"}`, http.StatusServiceUnavailable)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"allowed":true}`))
	}))
	defer server.Close()
	checker, err := NewChecker(Config{APIURL: server.URL, StoreID: testULID, ModelID: testULID})
	if err != nil {
		t.Fatal(err)
	}
	allowed, err := checker.Check(context.Background(), "user:x", "capability:rerun", "invoke", false)
	if err != nil || !allowed || attempts.Load() != 3 {
		t.Fatalf("Check() = (%t,%v), attempts=%d; want allow after exactly 2 retries", allowed, err, attempts.Load())
	}
}

func TestCheckerUsesConfiguredAPITokenAndDoesNotRetryClientErrors(t *testing.T) {
	var attempts atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		attempts.Add(1)
		if r.Header.Get("Authorization") != "Bearer test-secret" {
			t.Errorf("Authorization header = %q", r.Header.Get("Authorization"))
		}
		http.Error(w, `{"code":"validation_error"}`, http.StatusBadRequest)
	}))
	defer server.Close()
	checker, err := NewChecker(Config{APIURL: server.URL, StoreID: testULID, ModelID: testULID, APIToken: "test-secret"})
	if err != nil {
		t.Fatalf("NewChecker() error = %v", err)
	}
	if _, err := checker.Check(context.Background(), "user:x", "capability:rerun", "invoke", false); err == nil {
		t.Fatal("Check() succeeded after client error")
	}
	if attempts.Load() != 1 {
		t.Fatalf("client error attempts = %d, want 1", attempts.Load())
	}
}

// TestCheckerRetriesTransientStoreErrors pins the behaviour that enforcement
// depends on: when OpenFGA answers Check with "sql error: invalid connection"
// because a pooled datastore connection went stale, the client retries instead of
// surfacing the failure. The retry lives in the SDK; these tests keep its
// semantics from changing under us.
func TestCheckerRetriesTransientStoreErrors(t *testing.T) {
	var calls int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		n := atomic.AddInt32(&calls, 1)
		w.Header().Set("Content-Type", "application/json")
		if n == 1 {
			w.WriteHeader(http.StatusInternalServerError)
			_, _ = w.Write([]byte(`{"code":"internal_error","message":"sql error: invalid connection"}`))
			return
		}
		_, _ = w.Write([]byte(`{"allowed":true}`))
	}))
	defer server.Close()

	checker, err := NewChecker(Config{APIURL: server.URL, StoreID: testULID, ModelID: testULID})
	if err != nil {
		t.Fatal(err)
	}
	allowed, err := checker.Check(context.Background(), "user:google/sub/1", "capability:x", "read", false)
	if err != nil || !allowed {
		t.Fatalf("Check() = (%t, %v), want the retry to succeed", allowed, err)
	}
	if got := atomic.LoadInt32(&calls); got != 2 {
		t.Fatalf("attempts = %d, want 2", got)
	}
}

func TestCheckerDoesNotRetryDefinitiveFailures(t *testing.T) {
	var calls int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		atomic.AddInt32(&calls, 1)
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusBadRequest)
		_, _ = w.Write([]byte(`{"code":"validation_error","message":"the 'user' field is malformed"}`))
	}))
	defer server.Close()

	checker, err := NewChecker(Config{APIURL: server.URL, StoreID: testULID, ModelID: testULID})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := checker.Check(context.Background(), "user:x", "capability:x", "read", false); err == nil {
		t.Fatal("Check() accepted a validation error")
	}
	if got := atomic.LoadInt32(&calls); got != 1 {
		t.Fatalf("attempts = %d, want 1: a definitive failure must not be retried", got)
	}
}

func TestCheckerGivesUpAfterBoundedRetries(t *testing.T) {
	var calls int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		atomic.AddInt32(&calls, 1)
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusServiceUnavailable)
		_, _ = w.Write([]byte(`{"code":"internal_error","message":"sql error: invalid connection"}`))
	}))
	defer server.Close()

	checker, err := NewChecker(Config{APIURL: server.URL, StoreID: testULID, ModelID: testULID})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := checker.Check(context.Background(), "user:x", "capability:x", "read", false); err == nil {
		t.Fatal("Check() succeeded against a permanently failing store")
	}
	// One attempt plus the configured retries; the bound is what keeps a degraded
	// store from turning every decision into an unbounded wait.
	if got := atomic.LoadInt32(&calls); got > 4 {
		t.Fatalf("attempts = %d, want at most 4 (bounded)", got)
	}
}
