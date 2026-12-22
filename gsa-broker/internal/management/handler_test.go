package management

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/onboarding"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func TestReadOnly(t *testing.T) {
	const email = "pilot@example.test"
	var snapshots Snapshots
	verify := func(ctx context.Context, raw string) (string, error) { return raw, nil }
	h := Handler(&snapshots, email, verify)
	const base = "/gsa-broker/api/v1/"
	get := func(method, path string, code int, tokens ...string) string {
		r := httptest.NewRequest(method, base+path, nil)
		for _, token := range tokens {
			r.Header.Add(Header, token)
		}
		r.Header.Set("X-User-Email", email)
		w := httptest.NewRecorder()
		h.ServeHTTP(w, r)
		if w.Code != code || w.Header().Get("Cache-Control") != "no-store" {
			t.Errorf("%s %s %d want %d", method, path, w.Code, code)
		}
		return w.Body.String()
	}
	get("GET", "me", 401)
	get("GET", "me", 401, email, email)
	get("GET", "me", 403, "machine@example.test")
	get("GET", "advisories", 503, email)
	snapshots.Store(&onboarding.Snapshot{CapturedAt: time.Now(), Items: []onboarding.Item{{ID: "abc", Status: "waiting_pr", Operation: &onboarding.Progress{ID: "op"}}, {ID: "def", Status: "paused"}}})
	for _, p := range []string{"me", "policies", "operations/op", "advisories/abc"} {
		get("GET", p, 200, email)
	}
	get("GET", "operations/other", 404, email)
	get("GET", "advisories/other", 404, email)
	get("POST", "advisories", 405, email)
	get("HEAD", "me", 405, email)
	get("GET", "credentials", 404, email)
	get("GET", "advisories?page=-1", 400, email)
	get("GET", "advisories?limit=1000", 400, email)
	if s := get("GET", "advisories?limit=1&page=2", 200, email); !strings.Contains(s, "paused") || strings.Contains(s, "waiting_pr") {
		t.Error("pagination")
	}
	var w = httptest.NewRecorder()
	r := httptest.NewRequest(http.MethodGet, base+"me", nil)
	r.Header.Set(Header, email)
	r.Header.Set("Authorization", "Bearer machine")
	h.ServeHTTP(w, r)
	if w.Code != 401 {
		t.Error("conflicting auth")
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
