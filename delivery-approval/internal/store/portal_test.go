package store_test

import (
	"context"
	"database/sql"
	"encoding/base64"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"regexp"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/approval"
	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/auth"
	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/config"
	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/delivery"
	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/dl"
	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/secure"
	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/store"
	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/web"
	"github.com/google/uuid"
)

type testActor string

func (actor testActor) Validate(context.Context, string) (*auth.Identity, error) {
	return &auth.Identity{Email: string(actor), Subject: string(actor)}, nil
}

type fakeDeliveryEndpoints struct {
	share                         string
	calls, notifications, revoked atomic.Int32
	unavailable                   atomic.Bool
}

func (d *fakeDeliveryEndpoints) Issue(_ context.Context, req dl.IssueRequest) (*dl.Share, error) {
	d.calls.Add(1)
	return &dl.Share{ID: d.share, DownloadURL: "https://example.invalid/test-private-url",
		Artifact: &dl.Artifact{BlobDigest: "sha256:" + strings.Repeat("a", 64), Size: 123}}, nil
}
func (d *fakeDeliveryEndpoints) Revoke(_ context.Context, id string) error {
	if d.unavailable.Load() {
		return context.DeadlineExceeded
	}
	if id == d.share {
		d.revoked.Add(1)
	}
	return nil
}
func (d *fakeDeliveryEndpoints) RevokeShare(ctx context.Context, id string) error {
	return d.Revoke(ctx, id)
}
func (d *fakeDeliveryEndpoints) Notify(_ context.Context, _ *store.Request, links []delivery.Link) error {
	if len(links) == 1 && links[0].DigestHex == strings.Repeat("a", 64) && links[0].URL == "https://example.invalid/test-private-url" {
		d.notifications.Add(1)
	}
	return nil
}

// Use the store package's disposable database so its other tests cannot
// truncate the tables while HTML and JSON are racing each other.
func TestPortalAndHTMLShareOneDecision(t *testing.T) {
	dsn := os.Getenv("DL_APPROVAL_TEST_TIDB_DSN")
	if dsn == "" {
		t.Skip("requires disposable TiDB")
	}
	ctx := t.Context()
	st, err := store.Open(ctx, dsn)
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	if err := st.Migrate(ctx); err != nil {
		t.Fatal(err)
	}
	cfg := config.Default()
	cfg.PortalAPI = true
	cfg.MaxPendingPerRequester = 1
	cfg.ApproverEmails = []string{"reviewer@example.com"}
	cfg.OIDCClientID = "example"
	if err := cfg.Validate(); err != nil {
		t.Fatal(err)
	}
	d := &fakeDeliveryEndpoints{share: uuid.NewString()}
	sealer, err := secure.New(make([]byte, 32))
	if err != nil {
		t.Fatal(err)
	}
	service := delivery.New(st, d, sealer, d, nil)
	me := uuid.NewString() + "@example.com"
	reviewer := cfg.ApproverEmails[0]
	handler := func(email string) http.Handler {
		return web.New(web.Options{Store: st, Config: config.NewManager(cfg), Auth: testActor(email), Delivery: service, Revoker: d})
	}
	token := base64.RawURLEncoding.EncodeToString(make([]byte, 32))
	key := uuid.NewString()
	write := func(actor, path, body string) *httptest.ResponseRecorder {
		r := httptest.NewRequest("POST", path, strings.NewReader(body))
		r.AddCookie(&http.Cookie{Name: "approval_csrf", Value: token})
		r.Header.Set("X-Approval-Id-Token", "test")
		r.Header.Set("Content-Type", "application/json")
		if !strings.HasPrefix(path, "/api/") {
			r.Header.Set("Content-Type", "application/x-www-form-urlencoded")
		}
		r.Header.Set("Origin", cfg.PublicURL)
		r.Header.Set("X-Approval-Account", actor)
		r.Header.Set("X-CSRF-Token", token)
		r.Header.Set("Idempotency-Key", key)
		w := httptest.NewRecorder()
		handler(actor).ServeHTTP(w, r)
		return w
	}
	var id string
	created := 0
	responses := make(chan *httptest.ResponseRecorder, 2)
	for range 2 {
		go func() {
			responses <- write(me, "/api/v1/requests", `{"files":[{"repository":"r.example.com/pd","tag":"v1","filename":"pd.tar.gz"}],"purpose":"customer-delivery","ttlSeconds":900}`)
		}()
	}
	for range 2 {
		w := <-responses
		var v struct{ ID string }
		if err := json.Unmarshal(w.Body.Bytes(), &v); err != nil || v.ID == "" || id != "" && id != v.ID {
			t.Fatalf("POST %d %s", w.Code, w.Body)
		}
		id = v.ID
		if w.Code == 201 {
			created++
		} else if w.Code != 200 {
			t.Fatal(w.Code)
		}
	}
	if created != 1 {
		t.Fatalf("%d creates", created)
	}
	// Exercise real rendered forms, including a stale revocation from before the decision.
	formToken := func(actor string) string {
		r := httptest.NewRequest("GET", "/requests/"+id, nil)
		r.AddCookie(&http.Cookie{Name: "approval_csrf", Value: token})
		r.Header.Set("X-Approval-Id-Token", "test")
		w := httptest.NewRecorder()
		handler(actor).ServeHTTP(w, r)
		m := regexp.MustCompile(`name="csrf" value="([^"]+)"`).FindStringSubmatch(w.Body.String())
		if w.Code != 200 || len(m) != 2 {
			t.Fatalf("missing HTML form for %s", actor)
		}
		return m[1]
	}
	reviewToken, revokeToken := formToken(reviewer), formToken(me)
	path := "/requests/" + id + "/approve"
	go func() { responses <- write(reviewer, path, url.Values{"csrf": {reviewToken}}.Encode()) }()
	go func() { responses <- write(reviewer, "/api/v1"+path, "{}") }()
	for range 2 {
		w := <-responses
		if w.Code != 303 && w.Code != 409 && w.Code != 200 {
			t.Fatalf("decision %d %s", w.Code, w.Body)
		}
	}
	for i := 0; i < 300; i++ {
		req, err := st.GetRequest(ctx, id)
		if err == nil && req.DeliveryStatus == store.DeliveryDelivered {
			break
		}
		time.Sleep(10 * time.Millisecond)
	}
	db, err := sql.Open("mysql", dsn)
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	var count int
	if err := db.QueryRowContext(ctx, "SELECT count(*) FROM request_events WHERE request_id=? AND action IN ('created','approved')", id).Scan(&count); err != nil || count != 2 || d.calls.Load() != 1 {
		t.Fatalf("events=%d deliveries=%d err=%v", count, d.calls.Load(), err)
	}

	if d.notifications.Load() != 1 {
		t.Fatal("expected one notification with a pinned digest")
	}
	for _, prefix := range []string{"", "/api/v1"} {
		r := httptest.NewRequest("GET", prefix+"/requests/"+id, nil)
		r.Header.Set("X-Approval-Id-Token", "test")
		r.Header.Set("X-Approval-Account", me)
		w := httptest.NewRecorder()
		handler(me).ServeHTTP(w, r)
		if w.Code != 200 || !strings.Contains(w.Body.String(), "pd.tar.gz") || strings.Contains(w.Body.String(), d.share) || strings.Contains(w.Body.String(), "test-private") {
			t.Fatalf("bad %s detail %d", prefix, w.Code)
		}
	}
	if w := write(me, "/requests/"+id+"/revoke", url.Values{"csrf": {revokeToken}, "expectedStatus": {"pending"}}.Encode()); w.Code != 409 {
		t.Errorf("stale HTML decision returned %d", w.Code)
	}
	d.unavailable.Store(true)
	if w := write(me, "/api/v1/requests/"+id+"/revoke", `{"expectedStatus":"approved"}`); w.Code != 503 || d.revoked.Load() != 0 {
		t.Fatalf("revoke %d calls %d", w.Code, d.revoked.Load())
	}
	req, err := st.GetRequest(ctx, id)
	if err != nil || req.Status != store.StatusRevoked || req.DeliveryStatus != store.DeliveryDelivered {
		t.Fatal("missing revocation or lost delivery history")
	}

	if !req.CleanupPending {
		t.Fatal("failed cleanup hidden")
	}
	d.unavailable.Store(false)
	for range 2 {
		approval.NewSweeper(st, d, nil).RetryRevocations(ctx)
	}
	req, err = st.GetRequest(ctx, id)
	if err != nil || req.CleanupPending || d.revoked.Load() != 1 {
		t.Fatalf("pending cleanup did not converge, calls=%d", d.revoked.Load())
	}
}
