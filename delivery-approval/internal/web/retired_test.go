package web

import (
	"net/http/httptest"
	"strings"
	"testing"
)

func TestRetiredPages(t *testing.T) {
	st := newFakeStore()
	h := portalHandler(t, st, user)
	for _, method := range []string{"GET", "HEAD"} {
		for _, path := range []string{"/", "/?file=a&tag=v1", "/pending", "/requests", "/requests/aa01?notice=already-decided", "/requests/a%2Fb", "/oauth2/callback", "/logout", "/missing"} {
			w := httptest.NewRecorder()
			h.ServeHTTP(w, requestWithToken(method, path, nil))
			if w.Code != 404 || w.Header().Get("Location") != "" || strings.Contains(w.Header().Get("Content-Type"), "text/html") || len(w.Result().Cookies()) != 0 {
				t.Errorf("%s %s: %d", method, path, w.Code)
			}
		}
		w := httptest.NewRecorder()
		h.ServeHTTP(w, requestWithToken(method, "/login?next=/pending", nil))
		if w.Code != 302 || w.Header().Get("Location") != "/web/delivery/requests" {
			t.Errorf("login %s: %d", method, w.Code)
		}
	}
	for _, path := range []string{"/requests", "/requests/aa01/approve", "/requests/aa01/reject", "/requests/aa01/revoke"} {
		w := httptest.NewRecorder()
		r := requestWithToken("POST", path, strings.NewReader("csrf=obsolete"))
		r.Header.Set("Content-Type", "application/x-www-form-urlencoded")
		h.ServeHTTP(w, r)
		if w.Code != 410 || w.Header().Get("Location") != "" || w.Header().Get("Cache-Control") != "no-store" || !strings.Contains(w.Body.String(), "/web/delivery/requests") {
			t.Errorf("POST %s: %d", path, w.Code)
		}
	}
	for _, path := range []string{"/login", "/requests", "/requests/aa01/approve"} {
		w := httptest.NewRecorder()
		method := "POST"
		if path == "/login" {
			method = "GET"
		}
		h.ServeHTTP(w, httptest.NewRequest(method, path, nil))
		if w.Code != 401 || w.Header().Get("Location") != "" {
			t.Errorf("anonymous %s: %d", path, w.Code)
		}
	}
	if st.created != nil || len(st.transitions) > 0 {
		t.Fatal("retired routes changed state")
	}
}
