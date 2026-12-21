package web

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/auth"
	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/config"
	"gopkg.in/yaml.v3"
)

func TestLegacyNavigation(t *testing.T) {
	cfg := *testConfig(t).Current()
	if err := yaml.Unmarshal([]byte("portal_api: true\nportal_url: https://approvals.example.com/web/delivery\nportal_redirect: true"), &cfg); err != nil {
		t.Fatal(err)
	}
	cfg.PublicURL = "https://approvals.example.com/dl/grants"
	if err := cfg.Validate(); err != nil {
		t.Fatal(err)
	}
	st := newFakeStore()
	h := New(Options{Store: st, Config: config.NewManager(&cfg), Auth: fakeAuth{identity: &auth.Identity{Email: user, Subject: "owner"}}})
	for path, to := range map[string]string{
		"/": "/new", "/requests": "/requests", "/pending": "/pending", "/login?next=//evil.invalid": "/requests",
		"/requests/1fc3d343-10ca-449d-ae69-ab68fd6c924e?approve=true":                                   "/requests/1fc3d343-10ca-449d-ae69-ab68fd6c924e",
		"/?repository=a%2Fb&tag=v1&file=f1&file=f2&files=f3%2Cf4&note=a%26b&ttl=10&next=//evil.invalid": "/new?file=f1&file=f2&files=f3%2Cf4&note=a%26b&repository=a%2Fb&tag=v1",
	} {
		for _, method := range []string{"GET", "HEAD"} {
			w := httptest.NewRecorder()
			h.ServeHTTP(w, requestWithToken(method, path, nil))
			if w.Code != 302 || w.Header().Get("Location") != "/web/delivery"+to || w.Header().Get("Cache-Control") != "no-store" || w.Header().Get("Referrer-Policy") != "no-referrer" {
				t.Errorf("%s %s: %d %q", method, path, w.Code, w.Header().Get("Location"))
			}
		}
	}
	for _, method := range []string{"GET", "HEAD"} {
		for _, query := range []string{"buildId=2&repository=a%2Fb&tag=v1&file=f", "buildId=&files=f", "buildId=2&note=n", "file=a&file=%ZZ"} {
			w := httptest.NewRecorder()
			h.ServeHTTP(w, requestWithToken(method, "/?"+query, nil))
			if w.Code != 400 || w.Header().Get("Location") != "" {
				t.Errorf("%s ambiguous query %q returned %d", method, query, w.Code)
			}
		}
	}
	for _, path := range []string{"/requests/..", "/requests/a%2fb", "/requests/b/approve", "/requests//x", "/requests/%5csecret", "/logout", "/oauth2/callback", "/unknown", "/requests/b/"} {
		w := httptest.NewRecorder()
		h.ServeHTTP(w, requestWithToken("GET", path, nil))
		if w.Code != 404 || w.Header().Get("Location") != "" {
			t.Errorf("%s = %d", path, w.Code)
		}
	}
	w := httptest.NewRecorder()
	h.ServeHTTP(w, httptest.NewRequest("GET", "/requests/abc", nil))
	if w.Code != 401 {
		t.Fatalf("anonymous = %d", w.Code)
	}
	for _, path := range []string{"/requests", "/requests/abc/approve", "/requests/abc/reject", "/requests/abc/revoke"} {
		w := httptest.NewRecorder()
		h.ServeHTTP(w, requestWithToken("POST", path, strings.NewReader("")))
		if w.Code != http.StatusForbidden {
			t.Errorf("POST %s = %d", path, w.Code)
		}
	}
	checkAPI(t, h, portalRequest(user, "/me", ""), 200)
	if st.created != nil || len(st.transitions) > 0 {
		t.Fatal("navigation mutated approval state")
	}
}

func TestPortalDestinations(t *testing.T) {
	for _, raw := range []string{"", "https://other.example.com/web/delivery", "https://approvals.example.com/dl/grants", "//evil", "https://approvals.example.com/web/delivery?next=/"} {
		cfg := *testConfig(t).Current()
		if err := yaml.Unmarshal([]byte("portal_api: true\nportal_cards: true\nportal_url: "+raw), &cfg); err != nil {
			t.Fatal(err)
		}
		if cfg.Validate() == nil {
			t.Errorf("accepted %q", raw)
		}
	}
}
