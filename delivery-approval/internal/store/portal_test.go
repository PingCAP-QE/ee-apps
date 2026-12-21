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
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/auth"
	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/config"
	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/store"
	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/web"
	"github.com/google/uuid"
)

type testActor string

func (actor testActor) Validate(context.Context, string) (*auth.Identity, error) {
	return &auth.Identity{Email: string(actor), Subject: string(actor)}, nil
}

type deliveries struct{ calls atomic.Int32 }

func (d *deliveries) Deliver(context.Context, string) error { d.calls.Add(1); return nil }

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
	cfg.ApproverEmails = []string{"reviewer@example.com"}
	cfg.OIDCClientID = "example"
	if err := cfg.Validate(); err != nil {
		t.Fatal(err)
	}
	d := new(deliveries)
	me := uuid.NewString() + "@example.com"
	reviewer := cfg.ApproverEmails[0]
	handler := func(email string) http.Handler {
		return web.New(web.Options{Store: st, Config: config.NewManager(cfg), Auth: testActor(email), Delivery: d})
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
	path := "/requests/" + id + "/approve"
	go func() { responses <- write(reviewer, path, url.Values{"csrf": {token}}.Encode()) }()
	go func() { responses <- write(reviewer, "/api/v1"+path, "{}") }()
	for range 2 {
		w := <-responses
		if w.Code != 303 && w.Code != 409 && w.Code != 200 {
			t.Fatalf("decision %d %s", w.Code, w.Body)
		}
	}
	for i := 0; i < 100 && d.calls.Load() == 0; i++ {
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
}
