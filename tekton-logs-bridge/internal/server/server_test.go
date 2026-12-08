package server

import (
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

type fakeSource struct {
	entries []any
	err     error
	filter  string
	calls   int
}

func (f *fakeSource) Entries(_ context.Context, filter string) ([]any, error) {
	f.calls++
	f.filter = filter
	if f.err != nil {
		return nil, f.err
	}
	return f.entries, nil
}

func newTestHandler(t *testing.T, src Source, opts ...func(*Options)) http.Handler {
	t.Helper()
	o := Options{
		Source:   src,
		Lookback: 7 * 24 * time.Hour,
		MaxBytes: 8 << 20,
		Now:      func() time.Time { return time.Date(2026, 12, 8, 12, 0, 0, 0, time.UTC) },
	}
	for _, fn := range opts {
		fn(&o)
	}
	h, err := New(o)
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	return h
}

func get(t *testing.T, h http.Handler, path string) *httptest.ResponseRecorder {
	t.Helper()
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, path, nil))
	return rec
}

func TestHealthz(t *testing.T) {
	h := newTestHandler(t, &fakeSource{})
	rec := get(t, h, "/healthz")
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
}

func TestLogsPathParsing(t *testing.T) {
	src := &fakeSource{entries: []any{"one line"}}
	h := newTestHandler(t, src)

	cases := []struct {
		name string
		path string
		want int
	}{
		{"three segments", "/logs/builds/build-pod/step-build", http.StatusOK},
		{"trailing slash", "/logs/builds/build-pod/step-build/", http.StatusNotFound},
		{"two segments", "/logs/builds/build-pod", http.StatusNotFound},
		{"four segments", "/logs/builds/pod/step/extra", http.StatusNotFound},
		{"empty namespace", "/logs//pod/step", http.StatusNotFound},
		{"empty container", "/logs/builds/pod/", http.StatusNotFound},
		{"bare prefix", "/logs/", http.StatusNotFound},
		{"root", "/", http.StatusNotFound},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := get(t, h, tc.path).Code; got != tc.want {
				t.Fatalf("%s: status = %d, want %d", tc.path, got, tc.want)
			}
		})
	}
}

func TestFilterScope(t *testing.T) {
	src := &fakeSource{entries: []any{"x"}}
	h := newTestHandler(t, src)
	get(t, h, "/logs/builds/build-pod/step-build")

	for _, want := range []string{
		`resource.type="k8s_container"`,
		`resource.labels.namespace_name="builds"`,
		`resource.labels.pod_name="build-pod"`,
		`resource.labels.container_name="step-build"`,
		`timestamp>="2026-12-01T12:00:00Z"`,
	} {
		if !strings.Contains(src.filter, want) {
			t.Errorf("filter missing %q:\n%s", want, src.filter)
		}
	}
}

func TestChronologicalOutput(t *testing.T) {
	// Cloud Logging returns newest first; the bridge must emit oldest first.
	src := &fakeSource{entries: []any{"third", "second", "first"}}
	rec := get(t, newTestHandler(t, src), "/logs/builds/pod/step")

	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	if got, want := rec.Body.String(), "first\nsecond\nthird\n"; got != want {
		t.Fatalf("body =\n%q\nwant\n%q", got, want)
	}
	if ct := rec.Header().Get("Content-Type"); !strings.HasPrefix(ct, "text/plain") {
		t.Fatalf("Content-Type = %q, want text/plain", ct)
	}
}

func TestNoEntriesIs404(t *testing.T) {
	src := &fakeSource{entries: nil}
	rec := get(t, newTestHandler(t, src), "/logs/builds/pod/step")
	if rec.Code != http.StatusNotFound {
		t.Fatalf("status = %d, want 404", rec.Code)
	}
	if rec.Body.Len() == 0 {
		t.Fatal("empty body, want an explanation")
	}
}

func TestSourceErrorIs502(t *testing.T) {
	src := &fakeSource{err: errors.New("logging down")}
	rec := get(t, newTestHandler(t, src), "/logs/builds/pod/step")
	if rec.Code != http.StatusBadGateway {
		t.Fatalf("status = %d, want 502", rec.Code)
	}
}

func TestAllowNamespaces(t *testing.T) {
	allowed := func(o *Options) { o.AllowNamespaces = []string{"builds", "qa-builds"} }

	t.Run("allowed", func(t *testing.T) {
		src := &fakeSource{entries: []any{"x"}}
		if got := get(t, newTestHandler(t, src, allowed), "/logs/qa-builds/pod/step").Code; got != http.StatusOK {
			t.Fatalf("status = %d, want 200", got)
		}
	})

	t.Run("denied", func(t *testing.T) {
		src := &fakeSource{entries: []any{"x"}}
		if got := get(t, newTestHandler(t, src, allowed), "/logs/kube-system/pod/step").Code; got != http.StatusForbidden {
			t.Fatalf("status = %d, want 403", got)
		}
		if src.calls != 0 {
			t.Fatalf("denied request reached the log source (%d calls)", src.calls)
		}
	})

	t.Run("empty list allows everything", func(t *testing.T) {
		src := &fakeSource{entries: []any{"x"}}
		if got := get(t, newTestHandler(t, src), "/logs/anything/pod/step").Code; got != http.StatusOK {
			t.Fatalf("status = %d, want 200", got)
		}
	})
}

func TestTruncation(t *testing.T) {
	// Newest first: the oldest line is dropped and replaced by a marker that
	// ends up at the top of the chronological output.
	src := &fakeSource{entries: []any{"newest", "middle", "oldest"}}
	h := newTestHandler(t, src, func(o *Options) { o.MaxBytes = 14 }) // "newest\nmiddle\n" == 14

	rec := get(t, h, "/logs/builds/pod/step")
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	if !strings.Contains(rec.Body.String(), "truncated") {
		t.Fatalf("body missing truncation marker:\n%s", rec.Body.String())
	}
	if strings.Contains(rec.Body.String(), "oldest") {
		t.Fatalf("body kept the dropped line:\n%s", rec.Body.String())
	}
}

func TestErrorPropagationFromSourceRead(t *testing.T) {
	// A source that fails mid-read must surface as 502, not a partial 200.
	src := &partialSource{entries: []any{"first"}, err: errors.New("iterator broke")}
	rec := get(t, newTestHandler(t, src), "/logs/builds/pod/step")
	if rec.Code != http.StatusBadGateway {
		t.Fatalf("status = %d, want 502", rec.Code)
	}
	body, _ := io.ReadAll(rec.Body)
	if strings.Contains(string(body), "first") {
		t.Fatalf("partial logs leaked into the error response: %s", body)
	}
}

type partialSource struct {
	entries []any
	err     error
}

func (p *partialSource) Entries(context.Context, string) ([]any, error) {
	return p.entries, p.err
}

func TestNewValidatesOptions(t *testing.T) {
	base := Options{Source: &fakeSource{}, Lookback: time.Hour, Now: time.Now}
	if _, err := New(Options{}); err == nil {
		t.Fatal("New without a source should fail")
	}
	o := base
	o.MaxBytes = -1
	if _, err := New(o); err == nil {
		t.Fatal("New with negative MaxBytes should fail")
	}
}
