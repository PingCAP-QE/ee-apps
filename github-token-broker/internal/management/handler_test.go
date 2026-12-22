package management

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/authz"
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/config"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

const policy = `
rules:
- caller: {namespace: ci, service_account: build}
  allow:
  - owner: org
    repositories: ["test-*", extra]
    max_permissions: {contents: read}
- caller: {namespace: ci, service_account: release}
  allow:
  - owner: other
    repositories: ["*"]
    max_permissions: {contents: write}
`

func fixture(t *testing.T) (*config.Store, *atomic.Int32) {
	t.Helper()
	calls := new(atomic.Int32)
	stub := httptest.NewTLSServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { calls.Add(1) }))
	t.Cleanup(stub.Close)
	d := t.TempDir()
	p := filepath.Join(d, "cfg")
	os.WriteFile(filepath.Join(d, "policy"), []byte(policy), 0600)
	os.WriteFile(p, []byte("github: {app_id: 1, private_key_path: /never-read, api_url: "+stub.URL+"}\ngsa: {url: "+stub.URL+", repository_patterns: ['*/*']}\npolicy: {file: policy}"), 0600)
	s, err := config.NewStore(p, nil)
	if err != nil {
		t.Fatal(err)
	}
	return s, calls
}
func TestNoIssuance(t *testing.T) {
	s, calls := fixture(t)
	for _, v := range []struct {
		who, level, extra, reason string
		allowed, gsa              bool
	}{
		{"build", "read", "", "matched", true, true}, {"missing", "read", "", "caller_or_owner", false, true},
		{"build", "write", "", "permission", false, false}, {"build", "read", "test-other", "repository", false, false},
		{"build", "read", "extra", "matched", true, false},
	} {
		r := Request{Caller: authz.Caller{Namespace: "ci", ServiceAccount: v.who}, Repo: "org/test-one", Permissions: map[string]string{"contents": v.level}}
		if v.extra != "" {
			r.Repositories = []string{"test-one", v.extra}
		}
		out, err := simulate(s.Snapshot(), r)
		if err != nil || out.Allowed != v.allowed || out.GSACandidate != v.gsa || out.Reason != v.reason || out.Digest != s.Snapshot().Digest || (out.Match != nil) != v.allowed {
			t.Fatalf("%+v => %+v %v", v, out, err)
		}
	}
	if calls.Load() != 0 {
		t.Fatal("called credential service")
	}
}
func TestReader(t *testing.T) {
	s, _ := fixture(t)
	h := Reader(s, "instance", "proof")
	for _, tt := range []struct {
		method, path, body string
		code               int
	}{
		{"GET", "/status", "", 200}, {"GET", "/policies?limit=1&page=1", "", 200},
		{"GET", "/policies?repo=org/test-one", "", 200}, {"GET", "/policies?limit=0", "", 400},
		{"POST", "/simulations", `{"caller":{"namespace":"ci","serviceAccount":"build"},"repo":"org/test-one"}`, 200},
		{"POST", "/simulations", `{"repo":"org/test-one","unexpected":42}`, 400},
		{"POST", "/simulations", `{"caller":{"namespace":"ci","serviceAccount":"build"},"repo":"org/test-one","repositories":["other"]}`, 400},
		{"POST", "/v1/token", "", 404}, {"GET", "/simulations", "", 405},
	} {
		for _, auth := range []bool{false, true} {
			r := httptest.NewRequest(tt.method, tt.path, strings.NewReader(tt.body))
			w := httptest.NewRecorder()
			if auth {
				r.Header.Set("Authorization", "Bearer proof")
			}
			h.ServeHTTP(w, r)
			want := tt.code
			if !auth {
				want = 401
			}
			if w.Code != want || strings.Contains(w.Body.String(), "never-read") || strings.Contains(w.Body.String(), "proof") {
				t.Errorf("%s %d %s", tt.path, w.Code, w.Body.String())
			}
			if auth && tt.code == 200 && strings.Contains(tt.path, "policies") && (!strings.Contains(w.Body.String(), "build") || strings.Contains(w.Body.String(), "release")) {
				t.Error("bad projection")
			}
		}
	}
}
func TestPilot(t *testing.T) {
	next := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get(Header) != "" {
			t.Fatal("forwarded token")
		}
		io.WriteString(w, "ok")
	})
	h := Gateway(func(_ context.Context, raw string) (string, error) {
		if raw == "invalid" {
			return "", errors.New("invalid")
		}
		return raw, nil
	}, next)
	for _, v := range []struct {
		method, path, email, origin string
		code                        int
	}{
		{"GET", "me", "", "", 401}, {"GET", "me", "invalid", "", 401}, {"GET", "me", "a@example.com", "", 200},
		{"GET", "policies", "a@example.com", "", 200}, {"GET", "status", "a@example.com", "", 200},
		{"POST", "simulations", "a@example.com", "null", 403}, {"POST", "simulations", "a@example.com", origin, 200}, {"POST", "policies", "a@example.com", origin, 405}, {"POST", "../v1/token", "a@example.com", origin, 404},
	} {
		r := httptest.NewRequest(v.method, prefix+v.path, nil)
		r.Header.Set(Header, v.email)
		r.Header.Set("Origin", v.origin)
		r.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		h.ServeHTTP(w, r)
		if w.Code != v.code || w.Header().Get("Cache-Control") != "no-store" {
			t.Fatalf("%s %d", v.path, w.Code)
		}
	}
}

// The fixture supplies the signed payload only for a known test signature.
type fixtureKeys struct{ payload []byte }

func (f fixtureKeys) VerifySignature(ctx context.Context, jwt string) ([]byte, error) {
	if !strings.HasSuffix(jwt, ".YQ") {
		return nil, errors.New("bad signature")
	}
	return f.payload, nil
}
func TestGoogleClaims(t *testing.T) {
	for _, bad := range []string{"", "iss", "aud", "sub", "exp", "email_verified", "hd", "signature", "iat"} {
		claims := map[string]any{"iss": issuer, "aud": "pilot", "sub": "123", "email": "reader@pingcap.com", "hd": "pingcap.com", "email_verified": true, "exp": time.Now().Unix() + 600, "iat": time.Now().Unix()}
		switch bad {
		case "exp":
			claims[bad] = time.Now().Unix() - 60
		case "iat":
			claims[bad] = time.Now().Unix() + 600
		case "iss", "aud", "hd":
			claims[bad] = "wrong"
		case "email_verified", "sub":
			delete(claims, bad)
		}
		data, _ := json.Marshal(claims)
		raw := "eyJhbGciOiJSUzI1NiJ9." + base64.RawURLEncoding.EncodeToString(data) + ".YQ"
		if bad == "signature" {
			raw += "AA"
		}
		_, err := verifier(fixtureKeys{data}, "pilot")(context.Background(), raw)
		if (err == nil) != (bad == "") {
			t.Errorf("case %q: %v", bad, err)
		}
	}
}

func TestRoutingOnlyDrift(t *testing.T) {
	s, _ := fixture(t)
	before := s.Snapshot()
	cfg := filepath.Join(filepath.Dir(s.Current().Policy.File), "cfg")
	data, err := os.ReadFile(cfg)
	if err != nil {
		t.Fatal(err)
	}
	if err = os.WriteFile(cfg, []byte(strings.Replace(string(data), "*/*", "other/*", 1)), 0600); err != nil {
		t.Fatal(err)
	}
	if err = s.Reload(); err != nil {
		t.Fatal(err)
	}
	input := Request{Caller: authz.Caller{Namespace: "ci", ServiceAccount: "build"}, Repo: "org/test-one", Digest: before.Digest}
	body, _ := json.Marshal(input)
	r := httptest.NewRequest("POST", "/simulations", strings.NewReader(string(body)))
	r.Header.Set("Authorization", "Bearer proof")
	w := httptest.NewRecorder()
	Reader(s, "replica", "proof").ServeHTTP(w, r)
	if w.Code != 409 {
		t.Fatalf("stale decision: %d", w.Code)
	}
}
