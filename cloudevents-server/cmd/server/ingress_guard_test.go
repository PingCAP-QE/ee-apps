package main

import (
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"

	"github.com/PingCAP-QE/ee-apps/cloudevents-server/pkg/config"
)

const testIngressSecret = "synthetic-events-secret"

func sign(secret, body string) string {
	mac := hmac.New(sha256.New, []byte(secret))
	_, _ = mac.Write([]byte(body))
	return "sha256=" + hex.EncodeToString(mac.Sum(nil))
}

// newGuardedRouter mounts the guard in front of a handler that echoes the body
// it received, so the tests can prove both the verdict and the bytes.
func newGuardedRouter(cfg config.EventsIngress) *gin.Engine {
	gin.SetMode(gin.TestMode)
	r := gin.New()
	r.POST("/events", newEventsIngressGuard(cfg), func(c *gin.Context) {
		body, err := io.ReadAll(c.Request.Body)
		if err != nil {
			c.String(http.StatusInternalServerError, "read failed")
			return
		}
		c.String(http.StatusOK, string(body))
	})
	return r
}

func post(t *testing.T, r *gin.Engine, body, signature string) *httptest.ResponseRecorder {
	t.Helper()

	req := httptest.NewRequest(http.MethodPost, "/events", strings.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	if signature != "" {
		req.Header.Set(hubSignature256Header, signature)
	}

	rec := httptest.NewRecorder()
	r.ServeHTTP(rec, req)
	return rec
}

func TestEventsIngressAcceptsSignedBody(t *testing.T) {
	const body = `{"specversion":"1.0","type":"dev.run.ci"}`
	r := newGuardedRouter(config.EventsIngress{SignatureKey: testIngressSecret})

	rec := post(t, r, body, sign(testIngressSecret, body))
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200 (body %q)", rec.Code, rec.Body.String())
	}
	if rec.Body.String() != body {
		t.Fatalf("handler saw %q, want %q", rec.Body.String(), body)
	}
}

func TestEventsIngressRejectsUnsignedOrForgedBody(t *testing.T) {
	const body = `{"specversion":"1.0","type":"dev.run.ci"}`
	r := newGuardedRouter(config.EventsIngress{SignatureKey: testIngressSecret})

	cases := map[string]string{
		"no header":            "",
		"other secret":         sign("not-the-secret", body),
		"different body":       sign(testIngressSecret, body+" "),
		"sha1 prefix":          "sha1=" + strings.Repeat("a", 40),
		"truncated hex":        "sha256=" + strings.Repeat("a", 62),
		"non-hex":              "sha256=" + strings.Repeat("z", 64),
		"prefix without value": "sha256=",
		"bare hex":             strings.Repeat("a", 64),
	}
	for name, signature := range cases {
		t.Run(name, func(t *testing.T) {
			rec := post(t, r, body, signature)
			if rec.Code != http.StatusUnauthorized {
				t.Fatalf("status = %d, want 401", rec.Code)
			}
			if strings.Contains(rec.Body.String(), testIngressSecret) {
				t.Fatalf("rejection leaked the secret: %q", rec.Body.String())
			}
		})
	}
}

func TestEventsIngressRejectsOversizedBody(t *testing.T) {
	// Exactly at the cap is allowed; one byte more is not.
	const limit = 64
	r := newGuardedRouter(config.EventsIngress{
		SignatureKey: testIngressSecret,
		MaxBodyBytes: limit,
	})

	atCap := strings.Repeat("a", limit)
	if rec := post(t, r, atCap, sign(testIngressSecret, atCap)); rec.Code != http.StatusOK {
		t.Fatalf("status = %d at the limit, want 200", rec.Code)
	}

	overCap := strings.Repeat("a", limit+1)
	// Signed correctly, so only the cap can reject it.
	rec := post(t, r, overCap, sign(testIngressSecret, overCap))
	if rec.Code != http.StatusRequestEntityTooLarge {
		t.Fatalf("status = %d, want 413", rec.Code)
	}
}

func TestEventsIngressKeepsUnsignedModeDeliberate(t *testing.T) {
	const body = `{"specversion":"1.0"}`
	r := newGuardedRouter(config.EventsIngress{AllowUnauthenticated: true})

	rec := post(t, r, body, "")
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200 in the deliberate rollout window", rec.Code)
	}
	if rec.Body.String() != body {
		t.Fatalf("handler saw %q, want %q", rec.Body.String(), body)
	}
}

func TestEventsIngressValidateRequiresAChoice(t *testing.T) {
	if err := (config.EventsIngress{}).Validate(); err == nil {
		t.Fatal("an empty ingress config must be refused, not silently open")
	}
	if err := (config.EventsIngress{SignatureKey: testIngressSecret}).Validate(); err != nil {
		t.Fatalf("signed config rejected: %v", err)
	}
	if err := (config.EventsIngress{AllowUnauthenticated: true}).Validate(); err != nil {
		t.Fatalf("explicit rollout config rejected: %v", err)
	}
}
