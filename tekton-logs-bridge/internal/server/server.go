// Package server implements the Tekton Dashboard --external-logs contract:
//
//	GET /logs/{namespace}/{pod}/{container} -> text/plain
//
// Tekton deletes a TaskRun's pod when the run finishes, so the Dashboard's
// pod-log fallback only helps if the lines were kept somewhere else. This
// handler reads them back from Cloud Logging, which keeps them after the pod
// (and even the node) is gone.
package server

import (
	"context"
	"errors"
	"fmt"
	"log"
	"net/http"
	"strings"
	"time"
)

// truncationMarker replaces the oldest lines when a response exceeds MaxBytes.
const truncationMarker = "… truncated by tekton-logs-bridge …"

// Source returns log payloads matching a Cloud Logging filter, newest first.
// Implementations must not reorder: the handler prints the lines in reverse.
type Source interface {
	Entries(ctx context.Context, filter string) ([]any, error)
}

// Options configures the handler.
type Options struct {
	// Source is the log backend, normally a Cloud Logging client.
	Source Source
	// Lookback bounds the query window; older entries are not searched.
	Lookback time.Duration
	// MaxBytes caps the response size. Zero means unlimited. On overflow the
	// oldest lines are replaced by truncationMarker.
	MaxBytes int
	// AllowNamespaces restricts which namespaces may be read. Empty allows all,
	// which is the default for a single-tenant cluster.
	AllowNamespaces []string
	// Now is injectable for tests; defaults to time.Now.
	Now func() time.Time
}

type server struct {
	source     Source
	lookback   time.Duration
	maxBytes   int
	allow      map[string]struct{}
	now        func() time.Time
	queryLimit time.Duration
}

// New builds the HTTP handler for /logs/... and /healthz.
func New(opts Options) (http.Handler, error) {
	if opts.Source == nil {
		return nil, errors.New("server: Source is required")
	}
	if opts.Lookback < 0 {
		return nil, fmt.Errorf("server: Lookback must not be negative, got %s", opts.Lookback)
	}
	if opts.MaxBytes < 0 {
		return nil, fmt.Errorf("server: MaxBytes must not be negative, got %d", opts.MaxBytes)
	}
	if opts.Now == nil {
		opts.Now = time.Now
	}
	if opts.Lookback == 0 {
		opts.Lookback = 7 * 24 * time.Hour
	}

	s := &server{
		source:     opts.Source,
		lookback:   opts.Lookback,
		maxBytes:   opts.MaxBytes,
		now:        opts.Now,
		queryLimit: 30 * time.Second,
	}
	if len(opts.AllowNamespaces) > 0 {
		s.allow = make(map[string]struct{}, len(opts.AllowNamespaces))
		for _, ns := range opts.AllowNamespaces {
			if ns = strings.TrimSpace(ns); ns != "" {
				s.allow[ns] = struct{}{}
			}
		}
	}

	// A bare ServeMux would answer /logs//pod/step with a 307 path cleanup
	// before the handler can reject it; keep the routing explicit instead.
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.URL.Path == "/healthz":
			w.WriteHeader(http.StatusOK)
		case strings.HasPrefix(r.URL.Path, "/logs/"):
			s.handleLogs(w, r)
		default:
			http.NotFound(w, r)
		}
	}), nil
}

func (s *server) handleLogs(w http.ResponseWriter, r *http.Request) {
	parts := strings.Split(strings.TrimPrefix(r.URL.Path, "/logs/"), "/")
	if len(parts) != 3 || parts[0] == "" || parts[1] == "" || parts[2] == "" {
		http.Error(w, "want /logs/{namespace}/{pod}/{container}", http.StatusNotFound)
		return
	}
	namespace, pod, container := parts[0], parts[1], parts[2]

	if s.allow != nil {
		if _, ok := s.allow[namespace]; !ok {
			http.Error(w, "namespace not allowed", http.StatusForbidden)
			return
		}
	}

	ctx, cancel := context.WithTimeout(r.Context(), s.queryLimit)
	defer cancel()

	filter := BuildFilter(namespace, pod, container, s.now().Add(-s.lookback))
	entries, err := s.source.Entries(ctx, filter)
	if err != nil {
		// The pod name is in the request already; no secret can leak here.
		log.Printf("query %s/%s/%s: %v", namespace, pod, container, err)
		http.Error(w, "cloud logging query failed", http.StatusBadGateway)
		return
	}

	lines := make([]string, 0, len(entries))
	for _, payload := range entries {
		if line := render(payload); line != "" {
			lines = append(lines, line)
		}
	}
	if len(lines) == 0 {
		// Not collected, pruned by retention, or a wrong name all look alike.
		http.Error(w, "no logs found", http.StatusNotFound)
		return
	}

	lines = truncate(lines, s.maxBytes)

	w.Header().Set("Content-Type", "text/plain; charset=utf-8")
	for i := len(lines) - 1; i >= 0; i-- {
		fmt.Fprintln(w, lines[i])
	}
}

// BuildFilter translates the Dashboard path into a Cloud Logging filter.
func BuildFilter(namespace, pod, container string, since time.Time) string {
	return fmt.Sprintf(`resource.type="k8s_container"
resource.labels.namespace_name=%q
resource.labels.pod_name=%q
resource.labels.container_name=%q
timestamp>=%q`, namespace, pod, container, since.UTC().Format(time.RFC3339))
}

// render flattens the payload shapes GKE agents emit. textPayload arrives as a
// plain string; jsonPayload arrives as a decoded map whose message field varies
// between emitters.
func render(payload any) string {
	switch p := payload.(type) {
	case string:
		return p
	case map[string]any:
		for _, key := range []string{"message", "log", "msg"} {
			if line, ok := p[key].(string); ok {
				return line
			}
		}
		return fmt.Sprintf("%v", p)
	default:
		return ""
	}
}

// truncate keeps the newest entries (the slice is newest first) and marks the
// cut so the Dashboard does not silently hide the beginning of a log.
func truncate(lines []string, maxBytes int) []string {
	if maxBytes <= 0 {
		return lines
	}
	size := 0
	for i, line := range lines {
		if size += len(line) + 1; size > maxBytes {
			kept := make([]string, i, i+1)
			copy(kept, lines[:i])
			return append(kept, truncationMarker)
		}
	}
	return lines
}
