package observability

import (
	"context"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/PingCAP-QE/ee-apps/authzd/internal/decision"
)

func TestRecorderLogsOnlyStructuredDecisionFieldsAndExposesPrivateProbes(t *testing.T) {
	var output strings.Builder
	logger := slog.New(slog.NewJSONHandler(&output, nil))
	recorder := NewRecorder(logger)
	recorder.Record(context.Background(), decision.AuditEvent{
		DecisionID: "id-1", Principal: "user:issuer|sub", Capability: "capability:build#rerun",
		Outcome: "allow", Reason: "authorized", ModelID: "model-1", RegistryVersion: "registry-1",
		ResolverVersion: "catalog-1", CorrelationID: "request-1",
	})
	recorder.Record(context.Background(), decision.AuditEvent{Outcome: "error", Reason: "openfga_error"})
	if strings.Contains(output.String(), "secret-token") || strings.Contains(output.String(), "Bearer ") {
		t.Fatalf("audit output contains sensitive credential material: %s", output.String())
	}

	handler := recorder.Handler(func() bool { return false })
	for _, tc := range []struct {
		path string
		want int
	}{
		{path: "/healthz", want: http.StatusOK},
		{path: "/readyz", want: http.StatusServiceUnavailable},
		{path: "/metrics", want: http.StatusOK},
		{path: "/missing", want: http.StatusNotFound},
	} {
		rr := httptest.NewRecorder()
		handler.ServeHTTP(rr, httptest.NewRequest(http.MethodGet, tc.path, nil))
		if rr.Code != tc.want {
			t.Errorf("%s status = %d, want %d", tc.path, rr.Code, tc.want)
		}
		if tc.path == "/metrics" && !strings.Contains(rr.Body.String(), `authzd_decisions_total{outcome="error"} 1`) {
			t.Errorf("error decision metric missing: %s", rr.Body.String())
		}
	}
	ready := httptest.NewRecorder()
	handler.ServeHTTP(ready, httptest.NewRequest(http.MethodGet, "/readyz", nil))
	if ready.Code != http.StatusServiceUnavailable {
		t.Fatalf("nil readiness callback status = %d, want unavailable", ready.Code)
	}
	readyHandler := recorder.Handler(func() bool { return true })
	ready = httptest.NewRecorder()
	readyHandler.ServeHTTP(ready, httptest.NewRequest(http.MethodGet, "/readyz", nil))
	if ready.Code != http.StatusOK {
		t.Fatalf("ready status = %d, want OK", ready.Code)
	}
}

func TestRecorderMeasuresDecisionDurationPerOutcome(t *testing.T) {
	var output strings.Builder
	recorder := NewRecorder(slog.New(slog.NewJSONHandler(&output, nil)))

	// 10ms lands in the 0.025 bucket but not in 0.01.
	recorder.Record(context.Background(), decision.AuditEvent{
		Outcome: "allow", Reason: "authorized", StartedAt: time.Now().Add(-10 * time.Millisecond),
	})
	// 2s lands in 2.5 but not in 1: a slow dependency must not be averaged into
	// the fast allows.
	recorder.Record(context.Background(), decision.AuditEvent{
		Outcome: "error", Reason: "openfga_error", StartedAt: time.Now().Add(-2 * time.Second),
	})
	// No start time: nothing to measure, and the count must not move.
	recorder.Record(context.Background(), decision.AuditEvent{Outcome: "deny", Reason: "identity_missing"})

	body := metricBody(t, recorder)

	for _, want := range []string{
		`# TYPE authzd_decision_duration_seconds histogram`,
		`authzd_decision_duration_seconds_bucket{outcome="allow",le="0.01"} 0`,
		`authzd_decision_duration_seconds_bucket{outcome="allow",le="0.025"} 1`,
		`authzd_decision_duration_seconds_bucket{outcome="allow",le="+Inf"} 1`,
		`authzd_decision_duration_seconds_count{outcome="allow"} 1`,
		`authzd_decision_duration_seconds_bucket{outcome="error",le="1"} 0`,
		`authzd_decision_duration_seconds_bucket{outcome="error",le="2.5"} 1`,
		`authzd_decision_duration_seconds_count{outcome="error"} 1`,
		`authzd_decision_duration_seconds_count{outcome="deny"} 0`,
	} {
		if !strings.Contains(body, want) {
			t.Fatalf("metrics missing %q:\n%s", want, body)
		}
	}
}

func metricBody(t *testing.T, recorder *Recorder) string {
	t.Helper()
	recorderResponse := httptest.NewRecorder()
	recorder.Handler(nil).ServeHTTP(recorderResponse, httptest.NewRequest(http.MethodGet, "/metrics", nil))
	return recorderResponse.Body.String()
}
