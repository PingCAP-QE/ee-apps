package registrations

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/credentials"
	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/onboarding"
)

const operator = "security-operator@example.com"
const advisoryURL = "https://github.com/example-org/example-repo/security/advisories/GHSA-aaaa-bbbb-cccc"

type subjectReviewer struct{}

func (subjectReviewer) ReviewSubject(_ context.Context, token string) (string, error) {
	switch token {
	case "operator-proof":
		return operator, nil
	case "reader-proof":
		return "reader@example.com", nil
	case "relay-proof":
		return "system:serviceaccount:broker:relay", nil
	case "unavailable":
		return "", credentials.ErrUnavailable
	}
	return "", errors.New("private-review-error")
}

type resolverFunc func(context.Context, onboarding.Config, string, string) (onboarding.Repository, onboarding.Advisory, error)

func (f resolverFunc) Resolve(c context.Context, cfg onboarding.Config, r, g string) (onboarding.Repository, onboarding.Advisory, error) {
	return f(c, cfg, r, g)
}

type apiFixture struct {
	opts   Options
	cfg    onboarding.Config
	policy Policy
	calls  atomic.Int32
}

func jsonFile(t *testing.T, path string, v any) {
	t.Helper()
	b, e := json.Marshal(v)
	if e != nil {
		t.Fatal(e)
	}
	if e = os.WriteFile(path, b, 0600); e != nil {
		t.Fatal(e)
	}
}
func fixture(t *testing.T) *apiFixture {
	t.Helper()
	dir := t.TempDir()
	store, e := onboarding.OpenStore(filepath.Join(dir, "ledger"))
	if e != nil {
		t.Fatal(e)
	}
	t.Cleanup(func() { store.Close() })
	f := &apiFixture{cfg: onboarding.Config{BotID: 2, AdminID: 1, AdminTokenFile: "admin-token", InvitationTokenFile: "invite-token", SourceTokenFile: "source-token"}, policy: Policy{Operators: []string{operator}, Readers: []string{"reader@example.com"}, AllowedUpstreams: []string{"example-org/example-repo"}, MaxTTLSeconds: 604800}}
	path := filepath.Join(dir, "ledger", "registry.json")
	if e = onboarding.ImportRegistry(f.cfg, store, path); e != nil {
		t.Fatal(e)
	}
	registry, e := onboarding.OpenRegistry(filepath.Dir(path), path)
	if e != nil {
		t.Fatal(e)
	}
	now := time.Date(2026, 12, 16, 0, 0, 0, 0, time.UTC)
	f.opts = Options{Registry: registry, ConfigFile: filepath.Join(dir, "config.json"), LedgerFile: filepath.Join(dir, "ledger", "ledger.json"), PolicyFile: filepath.Join(dir, "policy.json"), Reviewer: subjectReviewer{}, Now: func() time.Time { return now }}
	f.opts.Resolver = resolverFunc(func(_ context.Context, _ onboarding.Config, upstream, ghsa string) (onboarding.Repository, onboarding.Advisory, error) {
		f.calls.Add(1)
		return onboarding.Repository{ID: 10, FullName: upstream}, onboarding.Advisory{GHSA: ghsa, State: "draft", Fork: &onboarding.Repository{ID: 20, FullName: "example-org/private-fork", Private: true}}, nil
	})
	jsonFile(t, f.opts.ConfigFile, f.cfg)
	jsonFile(t, f.opts.PolicyFile, f.policy)
	return f
}
func (f *apiFixture) body() string {
	b, _ := json.Marshal(createRequest{AdvisoryURL: advisoryURL, ExpiresAt: f.opts.Now().Add(24 * time.Hour)})
	return string(b)
}
func request(h http.Handler, method, path, body, proof, key string) *httptest.ResponseRecorder {
	r := httptest.NewRequest(method, path, strings.NewReader(body))
	if proof != "" {
		r.Header.Set("Authorization", "Bearer "+proof)
	}
	if key != "" {
		r.Header.Set("Idempotency-Key", key)
	}
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	return w
}
func result(t *testing.T, w *httptest.ResponseRecorder, status int) View {
	t.Helper()
	if w.Code != status {
		t.Fatalf("status = %d, want %d: %s", w.Code, status, w.Body.String())
	}
	var v View
	if e := json.Unmarshal(w.Body.Bytes(), &v); e != nil {
		t.Fatal(e)
	}
	return v
}
func TestRegistrationCreateRetryRestartAndRevoke(t *testing.T) {
	f := fixture(t)
	changes := 0
	f.opts.Changed = func() { changes++ }
	h := NewHandler(f.opts)
	w := request(h, "POST", "/v1/registrations", f.body(), "operator-proof", "request-one")
	v := result(t, w, 202)
	if v.ApprovedBy != operator || v.UpstreamID != 10 || v.ForkID != 20 || v.State != "pending_reconciliation" || !v.Enabled || v.ApprovedAt != f.opts.Now() || w.Header().Get("Location") != "/v1/registrations/"+v.ID || changes != 1 {
		t.Fatal("create did not bind server approval and source")
	}
	b, e := os.ReadFile(f.opts.ConfigFile)
	if e != nil || strings.Contains(string(b), v.ID) {
		t.Fatal("API wrote registrations back to the Secret")
	}
	v2 := result(t, request(h, "POST", "/v1/registrations", f.body(), "operator-proof", "request-one"), 200)
	if v2.ID != v.ID || f.calls.Load() != 1 {
		t.Fatal("retry repeated metadata resolution or created a new operation")
	}
	different := strings.Replace(f.body(), f.opts.Now().Add(24*time.Hour).Format(time.RFC3339), f.opts.Now().Add(48*time.Hour).Format(time.RFC3339), 1)
	if request(h, "POST", "/v1/registrations", different, "operator-proof", "request-one").Code != 409 {
		t.Fatal("idempotency key was reused for different approval")
	}
	if request(h, "POST", "/v1/registrations", f.body(), "operator-proof", "request-two").Code != 409 {
		t.Fatal("concurrent active scope accepted")
	}
	v2 = result(t, request(h, "GET", "/v1/registrations/"+v.ID, "", "reader-proof", ""), 200)
	if v2.ID != v.ID {
		t.Fatal("reader cannot query approval")
	}
	revoked := result(t, request(h, "POST", "/v1/registrations/"+v.ID+"/revoke", "", "operator-proof", ""), 200)
	if revoked.Enabled || revoked.State != "revoked" || revoked.RevokedBy != operator || revoked.RevokedAt == nil {
		t.Fatal("revocation was not persisted")
	}
	repeated := result(t, request(h, "POST", "/v1/registrations/"+v.ID+"/revoke", "", "operator-proof", ""), 200)
	if *repeated.RevokedAt != *revoked.RevokedAt {
		t.Fatal("retry rewrote revocation audit")
	}
	r, e := onboarding.OpenRegistry(filepath.Dir(f.opts.LedgerFile), filepath.Join(filepath.Dir(f.opts.LedgerFile), "registry.json"))
	if e != nil {
		t.Fatal(e)
	}
	f.opts.Registry = r
	h = NewHandler(f.opts)
	replay := result(t, request(h, "POST", "/v1/registrations", f.body(), "operator-proof", "request-one"), 200)
	if replay.ID != v.ID || replay.Enabled {
		t.Fatal("restart/retry reactivated revoked approval")
	}
	fresh := result(t, request(h, "POST", "/v1/registrations", f.body(), "operator-proof", "request-three"), 202)
	if fresh.ID == v.ID {
		t.Fatal("new approval reused revoked operation")
	}
	cfg, e := r.LoadConfig(f.opts.ConfigFile)
	if e != nil || len(cfg.Registrations) != 1 || cfg.Registrations[0].OperationID != fresh.ID {
		t.Fatal("new approval was not shared with reconciliation")
	}
}
func TestRegistrationAuthenticationAndPolicyReload(t *testing.T) {
	for _, tc := range []struct {
		proof  string
		status int
	}{{"", 401}, {"invalid", 401}, {"unavailable", 503}, {"relay-proof", 403}, {"reader-proof", 403}} {
		f := fixture(t)
		h := NewHandler(f.opts)
		w := request(h, "POST", "/v1/registrations", f.body(), tc.proof, "key")
		if w.Code != tc.status || f.calls.Load() != 0 {
			t.Fatalf("proof case: status %d, want %d", w.Code, tc.status)
		}
		if strings.Contains(w.Body.String(), "private-review-error") {
			t.Fatal("authentication detail leaked")
		}
	}
	f := fixture(t)
	h := NewHandler(f.opts)
	v := result(t, request(h, "POST", "/v1/registrations", f.body(), "operator-proof", "key"), 202)
	for _, path := range []string{"/v1/registrations", "/v1/registrations/" + v.ID + "/revoke"} {
		if request(h, "POST", path, "", "reader-proof", "key").Code != 403 {
			t.Fatal("reader acquired mutation permissions")
		}
	}
	r := httptest.NewRequest("GET", "/v1/registrations/"+v.ID, nil)
	r.Header.Add("Authorization", "Bearer operator-proof")
	r.Header.Add("Authorization", "Bearer reader-proof")
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	if w.Code != 401 {
		t.Fatal("duplicate authentication headers accepted")
	}
	f.policy.Operators = []string{"another-operator@example.com"}
	jsonFile(t, f.opts.PolicyFile, f.policy)
	if request(h, "GET", "/v1/registrations/"+v.ID, "", "operator-proof", "").Code != 403 {
		t.Fatal("removed operator remained authorized")
	}
	f.policy.AllowedUpstreams = []string{"other/repo"}
	jsonFile(t, f.opts.PolicyFile, f.policy)
	if request(h, "GET", "/v1/registrations/"+v.ID, "", "reader-proof", "").Code != 403 {
		t.Fatal("repository scope policy was ignored")
	}
	os.WriteFile(f.opts.PolicyFile, []byte(`{`), 0600)
	if request(h, "GET", "/v1/registrations/"+v.ID, "", "reader-proof", "").Code != 503 {
		t.Fatal("broken policy failed open")
	}
}
func TestRegistrationRejectsForgedAndInvalidInput(t *testing.T) {
	f := fixture(t)
	h := NewHandler(f.opts)
	bodies := []string{`{}`, `null`, f.body() + `{}`, strings.Repeat("x", 4097), strings.Replace(f.body(), `}`, `,"approved_by":"forged"}`, 1), strings.Replace(f.body(), `}`, `,"upstream_repo_id":1}`, 1), strings.Replace(f.body(), `}`, `,"advisory_url":"`+advisoryURL+`"}`, 1)}
	for _, u := range []string{strings.Replace(advisoryURL, "https:", "http:", 1), strings.Replace(advisoryURL, "github.com", "github.com.evil", 1), strings.Replace(advisoryURL, "github.com", "user@github.com", 1), advisoryURL + "?x=1", advisoryURL + "#fragment", strings.Replace(advisoryURL, "example-org", "example%2dorg", 1)} {
		b, _ := json.Marshal(createRequest{u, f.opts.Now().Add(time.Hour)})
		bodies = append(bodies, string(b))
	}
	for _, expiry := range []time.Time{f.opts.Now(), f.opts.Now().Add(-time.Hour), f.opts.Now().Add(8 * 24 * time.Hour)} {
		b, _ := json.Marshal(createRequest{advisoryURL, expiry})
		bodies = append(bodies, string(b))
	}
	for _, body := range bodies {
		if w := request(h, "POST", "/v1/registrations", body, "operator-proof", "key"); w.Code != 400 {
			t.Fatalf("invalid input returned %d", w.Code)
		}
	}
	if f.calls.Load() != 0 {
		t.Fatal("invalid request reached GitHub")
	}
	if request(h, "POST", "/v1/registrations", f.body(), "operator-proof", "").Code != 400 {
		t.Fatal("missing idempotency key accepted")
	}
	body := strings.Replace(f.body(), "example-org/example-repo", "other/repo", 1)
	if request(h, "POST", "/v1/registrations", body, "operator-proof", "key").Code != 403 {
		t.Fatal("unapproved upstream accepted")
	}
}
func TestRegistrationValidatesAuthoritativeDraftAndPrivateFork(t *testing.T) {
	for _, kind := range []string{"published", "public", "no fork", "same id", "wrong upstream", "wrong advisory", "unavailable"} {
		t.Run(kind, func(t *testing.T) {
			f := fixture(t)
			original := f.opts.Resolver
			f.opts.Resolver = resolverFunc(func(ctx context.Context, cfg onboarding.Config, r, g string) (onboarding.Repository, onboarding.Advisory, error) {
				repo, a, e := original.Resolve(ctx, cfg, r, g)
				switch kind {
				case "published":
					a.State = "published"
				case "public":
					a.Fork.Private = false
				case "no fork":
					a.Fork = nil
				case "same id":
					a.Fork.ID = repo.ID
				case "wrong upstream":
					repo.FullName = "other/repo"
				case "wrong advisory":
					a.GHSA = "GHSA-dddd-eeee-ffff"
				case "unavailable":
					e = errors.New("private-github-error")
				}
				return repo, a, e
			})
			w := request(NewHandler(f.opts), "POST", "/v1/registrations", f.body(), "operator-proof", "key")
			want := 400
			if kind == "unavailable" {
				want = 502
			}
			if w.Code != want || strings.Contains(w.Body.String(), "private-github-error") {
				t.Fatalf("invalid source returned %d", w.Code)
			}
			cfg, e := f.opts.Registry.LoadConfig(f.opts.ConfigFile)
			if e != nil || len(cfg.Registrations) != 0 {
				t.Fatal("invalid source persisted")
			}
		})
	}
}
func TestRegistrationStatusReadsDiskAndRedactsInternalLedger(t *testing.T) {
	f := fixture(t)
	h := NewHandler(f.opts)
	v := result(t, request(h, "POST", "/v1/registrations", f.body(), "operator-proof", "key"), 202)
	entry, e := f.opts.Registry.Get(v.ID)
	if e != nil {
		t.Fatal(e)
	}
	record := &onboarding.Record{Registration: entry.Registration, Fingerprint: entry.Registration.Fingerprint(), BotID: 2, State: onboarding.AccessReady, VerifiedAt: f.opts.Now(), Reason: "private-github-body with spaces"}
	jsonFile(t, f.opts.LedgerFile, map[string]*onboarding.Record{v.ID: record})
	w := request(h, "GET", "/v1/registrations/"+v.ID, "", "reader-proof", "")
	status := result(t, w, 200)
	if status.ObservedState != onboarding.AccessReady || status.VerifiedAt == nil || status.Reason != "reconciliation_incomplete" {
		t.Fatal("status did not read sanitized observation")
	}
	for _, s := range []string{"fingerprint", "private-github-body", "source-token", "admin-token", "events"} {
		if strings.Contains(w.Body.String(), s) {
			t.Fatal("private ledger data leaked")
		}
	}
	if w.Header().Get("Cache-Control") != "no-store" {
		t.Fatal("private status may be cached")
	}
	record.Fingerprint = "changed"
	jsonFile(t, f.opts.LedgerFile, map[string]*onboarding.Record{v.ID: record})
	status = result(t, request(h, "GET", "/v1/registrations/"+v.ID, "", "reader-proof", ""), 200)
	if status.State != "blocked" {
		t.Fatal("mismatched approval reported ready")
	}
	os.WriteFile(f.opts.LedgerFile, []byte(`{`), 0600)
	if request(h, "GET", "/v1/registrations/"+v.ID, "", "reader-proof", "").Code != 503 {
		t.Fatal("corrupt ledger was hidden")
	}
	if request(h, "POST", "/v1/registrations/"+v.ID+"/revoke", `{}`, "operator-proof", "").Code != 400 {
		t.Fatal("revoke accepted mutable fields")
	}
}

func TestRegistrationPolicyRejectsUnsafeConfiguration(t *testing.T) {
	for _, kind := range []string{"empty operators", "wildcard actor", "anonymous", "duplicate actor", "empty upstreams", "invalid upstream", "duplicate upstream", "zero ttl", "excess ttl", "invalid inviter", "duplicate inviter", "unknown field", "duplicate key"} {
		t.Run(kind, func(t *testing.T) {
			f := fixture(t)
			p := f.policy
			switch kind {
			case "empty operators":
				p.Operators = nil
			case "wildcard actor":
				p.Operators = []string{"*"}
			case "anonymous":
				p.Operators = []string{"system:anonymous"}
			case "duplicate actor":
				p.Operators = append(p.Operators, p.Operators[0])
			case "empty upstreams":
				p.AllowedUpstreams = nil
			case "invalid upstream":
				p.AllowedUpstreams = []string{"owner/*"}
			case "duplicate upstream":
				p.AllowedUpstreams = append(p.AllowedUpstreams, p.AllowedUpstreams[0])
			case "zero ttl":
				p.MaxTTLSeconds = 0
			case "excess ttl":
				p.MaxTTLSeconds = 31 * 24 * 60 * 60
			case "invalid inviter":
				p.InviterIDs = []int64{0}
			case "duplicate inviter":
				p.InviterIDs = []int64{1, 1}
			}
			jsonFile(t, f.opts.PolicyFile, p)
			if kind == "unknown field" {
				b, _ := json.Marshal(p)
				b = append(b[:len(b)-1], []byte(`,"unknown":true}`)...)
				os.WriteFile(f.opts.PolicyFile, b, 0600)
			}
			if kind == "duplicate key" {
				os.WriteFile(f.opts.PolicyFile, []byte(`{"operators":[],"operators":[]}`), 0600)
			}
			if _, err := ReadPolicy(f.opts.PolicyFile); err == nil {
				t.Fatal("unsafe management policy accepted")
			}
		})
	}
}

func TestRegistrationDoesNotPersistAfterLookupExpiryOrCancellation(t *testing.T) {
	for _, kind := range []string{"expired", "cancelled"} {
		t.Run(kind, func(t *testing.T) {
			f := fixture(t)
			body := f.body()
			now := f.opts.Now()
			original := f.opts.Resolver
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			f.opts.Resolver = resolverFunc(func(c context.Context, cfg onboarding.Config, r, g string) (onboarding.Repository, onboarding.Advisory, error) {
				repo, a, e := original.Resolve(c, cfg, r, g)
				if kind == "expired" {
					now = now.Add(48 * time.Hour)
				} else {
					cancel()
				}
				return repo, a, e
			})
			f.opts.Now = func() time.Time { return now }
			r := httptest.NewRequest("POST", "/v1/registrations", strings.NewReader(body)).WithContext(ctx)
			r.Header.Set("Authorization", "Bearer operator-proof")
			r.Header.Set("Idempotency-Key", "key")
			w := httptest.NewRecorder()
			NewHandler(f.opts).ServeHTTP(w, r)
			if w.Code != 400 {
				t.Fatalf("expired/cancelled request returned %d", w.Code)
			}
			cfg, err := f.opts.Registry.LoadConfig(f.opts.ConfigFile)
			if err != nil || len(cfg.Registrations) != 0 {
				t.Fatal("expired/cancelled approval persisted")
			}
		})
	}
}
