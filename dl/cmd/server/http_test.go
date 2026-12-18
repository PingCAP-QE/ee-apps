package main

import (
	"bytes"
	"log"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	httpmdlwr "goa.design/goa/v3/http/middleware"
)

func TestAccessLogSeparatesServerFailures(t *testing.T) {
	for _, tt := range []struct {
		code   int
		status string
	}{{200, "status=200"}, {404, "status=404"}, {503, "status=503"}} {
		t.Run(tt.status, func(t *testing.T) {
			var stdout, stderr bytes.Buffer
			adapter := accessLogger(log.New(&stdout, "", 0), log.New(&stderr, "", 0))
			h := httpmdlwr.Log(adapter)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.WriteHeader(tt.code)
			}))
			h.ServeHTTP(httptest.NewRecorder(), httptest.NewRequest(http.MethodGet, "/healthz", nil))
			if !strings.Contains(stdout.String(), "req=GET /healthz") {
				t.Fatalf("missing request on stdout: %q", stdout.String())
			}
			if tt.code >= 500 {
				if !strings.Contains(stderr.String(), tt.status) || strings.Contains(stdout.String(), tt.status) {
					t.Fatalf("server failure: stdout=%q stderr=%q", stdout.String(), stderr.String())
				}
			} else if stderr.Len() != 0 || !strings.Contains(stdout.String(), tt.status) {
				t.Fatalf("access: stdout=%q stderr=%q", stdout.String(), stderr.String())
			}
		})
	}
}
