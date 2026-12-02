package observability

import (
	"context"
	"fmt"
	"log/slog"
	"net/http"
	"sync/atomic"
	"time"

	"github.com/PingCAP-QE/ee-apps/authzd/internal/decision"
)

// Buckets for the decision duration, in seconds. The decision sits behind the
// Envoy filter timeout, so anything above a second is already a failure path; the
// last buckets exist so a pathological value does not all land in +Inf and hide
// the difference between "slow" and "the dependency was gone".
const (
	numBuckets = 11
	infBucket  = numBuckets
)

var decisionDurationBuckets = [numBuckets]float64{0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5}

// outcomeNames indexes the histogram series and matches the counter labels.
var outcomeNames = [...]string{"allow", "deny", "error"}

type Recorder struct {
	logger      *slog.Logger
	allowed     atomic.Uint64
	denied      atomic.Uint64
	errors      atomic.Uint64
	wouldDeny   atomic.Uint64
	duration    [len(outcomeNames)][infBucket + 1]atomic.Uint64
	durationSum [len(outcomeNames)]atomic.Uint64 // nanoseconds
}

func NewRecorder(logger *slog.Logger) *Recorder {
	if logger == nil {
		logger = slog.Default()
	}
	return &Recorder{logger: logger}
}

func outcomeIndex(outcome string) int {
	switch outcome {
	case "allow":
		return 0
	case "deny":
		return 1
	default:
		return 2
	}
}

// observe records one decision's duration. The outcome decides the series, so a
// deny caused by a slow dependency is visible instead of being averaged into the
// fast allows.
func (r *Recorder) observe(d time.Duration, outcome string) {
	index := outcomeIndex(outcome)
	seconds := d.Seconds()
	slot := infBucket
	for b, upper := range decisionDurationBuckets {
		if seconds <= upper {
			slot = b
			break
		}
	}
	r.duration[index][slot].Add(1)
	r.durationSum[index].Add(uint64(d.Nanoseconds()))
}

func (r *Recorder) Record(ctx context.Context, event decision.AuditEvent) {
	if !event.StartedAt.IsZero() {
		r.observe(time.Since(event.StartedAt), event.Outcome)
	}
	switch event.Outcome {
	case "allow":
		r.allowed.Add(1)
	case "deny":
		r.denied.Add(1)
	default:
		r.errors.Add(1)
	}
	if event.WouldDeny {
		r.wouldDeny.Add(1)
	}
	r.logger.InfoContext(ctx, "authorization decision",
		"decision_id", event.DecisionID,
		"principal", event.Principal,
		"capability", event.Capability,
		"resource_type", event.ResourceType,
		"resource_id", event.ResourceID,
		"outcome", event.Outcome,
		"would_deny", event.WouldDeny,
		"reason_code", event.Reason,
		"model_id", event.ModelID,
		"registry_version", event.RegistryVersion,
		"resolver_version", event.ResolverVersion,
		"correlation_id", event.CorrelationID,
	)
}

func (r *Recorder) writeMetrics(w http.ResponseWriter) {
	_, _ = fmt.Fprintf(w,
		"# TYPE authzd_decisions_total counter\nauthzd_decisions_total{outcome=\"allow\"} %d\nauthzd_decisions_total{outcome=\"deny\"} %d\nauthzd_decisions_total{outcome=\"error\"} %d\n# TYPE authzd_would_deny_total counter\nauthzd_would_deny_total %d\n",
		r.allowed.Load(), r.denied.Load(), r.errors.Load(), r.wouldDeny.Load(),
	)
	_, _ = fmt.Fprint(w, "# TYPE authzd_decision_duration_seconds histogram\n")
	for index, outcome := range outcomeNames {
		var cumulative uint64
		for bucket, upper := range decisionDurationBuckets {
			cumulative += r.duration[index][bucket].Load()
			_, _ = fmt.Fprintf(w, "authzd_decision_duration_seconds_bucket{outcome=%q,le=\"%g\"} %d\n", outcome, upper, cumulative)
		}
		cumulative += r.duration[index][infBucket].Load()
		_, _ = fmt.Fprintf(w, "authzd_decision_duration_seconds_bucket{outcome=%q,le=\"+Inf\"} %d\n", outcome, cumulative)
		_, _ = fmt.Fprintf(w, "authzd_decision_duration_seconds_sum{outcome=%q} %g\n", outcome, float64(r.durationSum[index].Load())/float64(time.Second))
		_, _ = fmt.Fprintf(w, "authzd_decision_duration_seconds_count{outcome=%q} %d\n", outcome, cumulative)
	}
}

func (r *Recorder) Handler(ready func() bool) http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte("ok\n"))
	})
	mux.HandleFunc("GET /readyz", func(w http.ResponseWriter, _ *http.Request) {
		if ready != nil && !ready() {
			http.Error(w, "not ready", http.StatusServiceUnavailable)
			return
		}
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte("ready\n"))
	})
	mux.HandleFunc("GET /metrics", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
		r.writeMetrics(w)
	})
	return mux
}
