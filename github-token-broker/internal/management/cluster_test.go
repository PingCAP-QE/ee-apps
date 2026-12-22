package management

import (
	"context"
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/config"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func TestCoverage(t *testing.T) {
	now := time.Now()
	r := Report{Instance: "a", ObservedAt: now, Target: "abc", Snapshot: config.Snapshot{Digest: "abc"}}
	b := r
	b.Instance = "b"
	if coverage([]Report{r, b}, 2, 2, now) != "consistent" {
		t.Fatal("healthy replicas")
	}
	for _, change := range []func(*Report){func(v *Report) { v.Target = "xyz" }, func(v *Report) { v.Instance = "a" }, func(v *Report) { v.Digest = "xyz" }, func(v *Report) { v.Failure = "invalid" }, func(v *Report) { v.ObservedAt = now.Add(-time.Minute) }} {
		bad := b
		change(&bad)
		if coverage([]Report{r, bad}, 2, 2, now) == "consistent" {
			t.Fatal("false consensus")
		}
	}
	if coverage([]Report{r}, 2, 2, now) == "consistent" || coverage([]Report{r, b}, 2, 3, now) == "consistent" {
		t.Fatal("ignored inventory")
	}
}
func TestCluster(t *testing.T) {
	s, calls := fixture(t)
	peer := httptest.NewTLSServer(Reader(s, "a", "proof"))
	defer peer.Close()
	c := &cluster{client: peer.Client(), proof: "proof", expected: 2, discover: func(context.Context) ([]string, error) { return []string{peer.URL}, nil }}
	for _, path := range []string{"/status", "/policies", "/simulations"} {
		method := "GET"
		if path == "/simulations" {
			method = "POST"
		}
		req := httptest.NewRequest(method, path, strings.NewReader(`{"caller":{"namespace":"ci","serviceAccount":"build"},"repo":"org/test-one"}`))
		w := httptest.NewRecorder()
		c.ServeHTTP(w, req)
		if w.Code != 200 || strings.Contains(w.Body.String(), "proof") {
			t.Fatal(w.Code)
		}
		if path == "/status" && (strings.Contains(w.Body.String(), "build") || !strings.Contains(w.Body.String(), "partial")) {
			t.Fatal("leaked policy or stale status")
		}
	}
	if calls.Load() != 0 {
		t.Fatal("issuer calls")
	}
}
