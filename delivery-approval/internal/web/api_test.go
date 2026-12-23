package web

import (
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/auth"
	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/store"
)

const (
	user       = "owner@example.com"
	reviewer   = "approver@example.com"
	targetJSON = `{"repository":"example.org/team/pd","tag":"master","filename":"pd.tar.gz"}`
	createJSON = `{"files":[` + targetJSON + `],"purpose":"customer-delivery","ttlSeconds":3600,"note":"demo"}`
)

func portalHandler(t *testing.T, st store.Store, email string) http.Handler {
	return New(Options{Revoker: &fakeRevoker{}, Config: testConfig(t), Store: st, Auth: fakeAuth{identity: &auth.Identity{Email: email, Subject: "subject-" + email}}})
}
func portalRequest(email, path, body string) *http.Request {
	method := "GET"
	if body != "" {
		method = "POST"
	}
	r := requestWithToken(method, "/api/v1"+path, strings.NewReader(body))
	token := base64.RawURLEncoding.EncodeToString(make([]byte, 32))
	r.AddCookie(&http.Cookie{Name: csrfCookie, Value: token})
	r.Header.Set("Origin", "https://approvals.example.com")
	r.Header.Set("Content-Type", "application/json")
	r.Header.Set("X-CSRF-Token", token)
	r.Header.Set("X-Approval-Account", email)
	r.Header.Set("Idempotency-Key", "client-key-0123456789")
	return r
}
func checkAPI(t *testing.T, h http.Handler, r *http.Request, code int) string {
	t.Helper()
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	if w.Code != code || !json.Valid(w.Body.Bytes()) || w.Header().Get("Cache-Control") != "no-store" {
		t.Fatalf("%s: got %d %s want %d", r.URL.Path, w.Code, w.Body.String(), code)
	}
	return w.Body.String()
}
func TestPortalIdentity(t *testing.T) {
	st := newFakeStore()
	r := portalRequest(user, "/me", "")
	h := portalHandler(t, st, user)
	if !strings.Contains(checkAPI(t, h, r, 200), user) {
		t.Fatal("missing account")
	}
	r.Header.Del("X-Approval-Id-Token")
	checkAPI(t, h, r, 401)
	r = portalRequest(user, "/csrf", "")
	r.Header.Del("Cookie")
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	c := w.Result().Cookies()
	if len(c) != 1 || !c[0].HttpOnly || !c[0].Secure || !validToken(c[0].Value) || !strings.Contains(w.Body.String(), c[0].Value) {
		t.Fatal("csrf mismatch")
	}
}
func TestPortalWriteGuards(t *testing.T) {
	st := newFakeStore()
	h := portalHandler(t, st, user)
	for k, v := range map[string]string{"Origin": "https://other.example", "X-CSRF-Token": "invalid", "Cookie": "", "X-Approval-Account": "other@example.com", "Content-Type": "text/plain", "Idempotency-Key": ""} {
		r := portalRequest(user, "/requests", createJSON)
		r.Header.Set(k, v)
		code := 403
		if k == "Content-Type" {
			code = 415
		}
		if k == "Idempotency-Key" {
			code = 400
		}
		checkAPI(t, h, r, code)
	}
	for _, bad := range []string{createJSON + "{}", strings.Replace(createJSON, "3600", "9999999", 1), strings.Replace(createJSON, "customer-delivery", "other", 1), strings.Replace(createJSON, "pd.tar.gz", "a b c", 1), strings.Replace(createJSON, targetJSON, strings.Repeat(targetJSON+",", 30)+targetJSON, 1)} {
		checkAPI(t, h, portalRequest(user, "/requests", bad), 400)
	}
	if st.created != nil {
		t.Fatal("rejected input mutated store")
	}
}
func TestPortalFlow(t *testing.T) {
	st := newFakeStore()
	owner := portalHandler(t, st, user)
	approver := portalHandler(t, st, reviewer)
	create := func(body string, code int) {
		t.Helper()
		checkAPI(t, owner, portalRequest(user, "/requests", body), code)
	}
	create(createJSON, 201)
	req := st.created
	st.pendingCount = 100
	create(createJSON, 200)
	create(strings.Replace(createJSON, "demo", "edited", 1), 409)
	if req != st.created {
		t.Fatal("replayed create")
	}
	req.Files[0].ShareID = "never-return"
	req.Files[0].DownloadURLCiphertext = []byte("secret")
	path := "/requests/" + req.ID
	for _, loc := range []string{path, "/requests"} {
		got := checkAPI(t, owner, portalRequest(user, loc, ""), 200)
		if strings.Contains(got, "never-return") || strings.Contains(got, "c2VjcmV0") || !strings.Contains(got, "pd.tar.gz") {
			t.Fatal(got)
		}
	}
	checkAPI(t, portalHandler(t, st, "nobody@example.com"), portalRequest("nobody@example.com", path, ""), 404)
	checkAPI(t, owner, portalRequest(user, "/pending", ""), 403)
	checkAPI(t, approver, portalRequest(reviewer, "/pending", ""), 200)
	checkAPI(t, owner, portalRequest(user, path+"/approve", "{}"), 403)
	checkAPI(t, approver, portalRequest(reviewer, path+"/approve", `{"note":"checked"}`), 200)
	checkAPI(t, approver, portalRequest(reviewer, path+"/reject", "{}"), 409)
	checkAPI(t, owner, portalRequest(user, path+"/revoke", `{"expectedStatus":"pending"}`), 409)
	checkAPI(t, owner, portalRequest(user, path+"/revoke", `{"expectedStatus":"approved"}`), 200)
	if len(st.transitions) != 2 {
		t.Fatal(st.transitions)
	}
	req.Status = store.StatusPending
	req.RequesterEmail = reviewer
	checkAPI(t, approver, portalRequest(reviewer, path+"/approve", "{}"), 403)
	req.RequesterEmail = user
	req.ExpiresAt = time.Now().Add(-time.Hour)
	checkAPI(t, approver, portalRequest(reviewer, path+"/approve", "{}"), 409)
}

func TestPortalErrorCorrelation(t *testing.T) {
	h := portalHandler(t, newFakeStore(), user)
	w := httptest.NewRecorder()
	h.ServeHTTP(w, portalRequest(user, "/pending", ""))
	var failure struct{ RequestID string }
	if err := json.Unmarshal(w.Body.Bytes(), &failure); err != nil || w.Code != 403 || failure.RequestID == "" || failure.RequestID != w.Header().Get("X-Request-ID") {
		t.Fatal("expected a traceable 403")
	}
}

func TestPortalRequestListContinuation(t *testing.T) {
	stamp := time.Now().UTC().Truncate(time.Microsecond)
	for _, path := range []string{"/requests", "/pending"} {
		t.Run(path, func(t *testing.T) {
			st := newFakeStore()
			email := user
			if path == "/pending" {
				email = reviewer
			}
			calls := 0
			st.list = func(list store.RequestList) ([]*store.Request, error) {
				calls++
				if list.Email != email || list.Limit != 101 || list.PendingAt.IsZero() != (path == "/requests") {
					t.Fatalf("incorrect list scope: %+v", list)
				}
				if path == "/pending" && list.Subject != "subject-"+reviewer {
					t.Fatalf("missing pending viewer subject: %+v", list)
				}
				first := 0
				if list.After != nil {
					if list.After.ID != "request-099" || !list.After.CreatedAt.Equal(stamp) {
						t.Fatalf("incorrect boundary: %+v", list.After)
					}
					first = 100
				}
				var rows []*store.Request
				for i := first; i <= 100; i++ {
					rows = append(rows, &store.Request{
						ID: fmt.Sprintf("request-%03d", i), RequesterEmail: user, Status: store.StatusPending,
						CreatedAt: stamp, ExpiresAt: stamp.Add(time.Hour),
					})
				}
				return rows, nil
			}
			h := portalHandler(t, st, email)
			page := func(path string, size int, last string) string {
				t.Helper()
				w := httptest.NewRecorder()
				h.ServeHTTP(w, portalRequest(email, path, ""))
				var rows []struct{ ID string }
				if err := json.Unmarshal(w.Body.Bytes(), &rows); err != nil || w.Code != 200 || len(rows) != size || rows[size-1].ID != last {
					t.Fatalf("incorrect page: got status %d and %d rows, err %v", w.Code, len(rows), err)
				}
				return w.Header().Get("X-Next-Cursor")
			}
			next := page(path, 100, "request-099")
			if next == "" || page(path+"?cursor="+next, 1, "request-100") != "" {
				t.Fatal("incorrect continuation headers")
			}
			for _, bad := range []string{"", "invalid", next + "&cursor=" + next} {
				checkAPI(t, h, portalRequest(email, path+"?cursor="+bad, ""), 400)
			}
			if calls != 2 {
				t.Fatalf("invalid cursors queried the store, got %d calls", calls)
			}
		})
	}
}

func TestThirtyPortalTargets(t *testing.T) {
	st := newFakeStore()
	files := make([]string, 30)
	for i := range files {
		files[i] = strings.Replace(targetJSON, "pd.tar.gz", fmt.Sprintf("pd-%02d.tar.gz", i), 1)
	}
	body := strings.Replace(createJSON, targetJSON, strings.Join(files, ","), 1)
	checkAPI(t, portalHandler(t, st, user), portalRequest(user, "/requests", body), 201)
	if len(st.created.Files) != 30 {
		t.Fatal("partial submission")
	}
}

func TestPortalFilesAndLimits(t *testing.T) {
	st := newFakeStore()
	h := portalHandler(t, st, user)
	write := func(body string, want int) { checkAPI(t, h, portalRequest(user, "/requests", body), want) }
	for _, bad := range []string{
		strings.Replace(createJSON, "example.org/team/pd", "bad/../path", 1),
		strings.Replace(createJSON, "master", "bad tag", 1),
		strings.Replace(createJSON, "pd.tar.gz", "../x", 1),
		strings.Replace(createJSON, targetJSON, "", 1),
	} {
		write(bad, 400)
	}
	st.pendingCount = testConfig(t).Current().MaxPendingPerRequester
	write(createJSON, 429)
	st.pendingCount = 0
	st.recentCount = testConfig(t).Current().MaxRequestsPerDay
	write(createJSON, 429)
	if st.created != nil {
		t.Fatal("invalid input or quota created a request")
	}
	st.recentCount = 0
	other := strings.Replace(targetJSON, "team/pd", "team/tidb", 1)
	write(strings.Replace(createJSON, targetJSON, targetJSON+","+other+","+targetJSON, 1), 201)
	if len(st.created.Files) != 2 || st.created.Files[1].Repository != "example.org/team/tidb" {
		t.Fatal("invalid deduplication across repositories")
	}
}

func TestPortalStoreFailures(t *testing.T) {
	st := newFakeStore()
	st.requests["a"] = &store.Request{ID: "a", RequesterEmail: user, Status: store.StatusPending}
	h := portalHandler(t, st, reviewer)
	st.getErr = errors.New("read failed")
	checkAPI(t, h, portalRequest(reviewer, "/requests/a", ""), 503)
	st.getErr = nil
	st.transitionErr = errors.New("decision failed")
	checkAPI(t, h, portalRequest(reviewer, "/requests/a/reject", "{}"), 503)
	if len(st.transitions) > 0 {
		t.Fatal("unexpected transition")
	}
}
