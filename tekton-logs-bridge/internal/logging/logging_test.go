package logging

import (
	"context"
	"errors"
	"net"
	"slices"
	"testing"
	"time"

	logpb "cloud.google.com/go/logging/apiv2/loggingpb"
	"google.golang.org/api/iterator"
	"google.golang.org/api/option"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/credentials/insecure"
	"google.golang.org/grpc/status"
	"google.golang.org/grpc/test/bufconn"
)

type recordingLoggingServer struct {
	logpb.UnimplementedLoggingServiceV2Server
	requests chan *logpb.ListLogEntriesRequest
}

const deniedFilter = `resource.type="k8s_container" AND timestamp>="2026-12-10T00:00:00Z" AND resource.labels.namespace_name="denied"`

func (s *recordingLoggingServer) ListLogEntries(_ context.Context, req *logpb.ListLogEntriesRequest) (*logpb.ListLogEntriesResponse, error) {
	s.requests <- req
	if req.GetFilter() == deniedFilter {
		return nil, status.Error(codes.PermissionDenied, "test denial")
	}
	return &logpb.ListLogEntriesResponse{}, nil
}

func TestSourceQueryScope(t *testing.T) {
	const project = "test-project"
	const view = "projects/test-project/locations/global/buckets/_Default/views/tekton-ee-cd"
	const filter = `resource.type="k8s_container" AND timestamp>="2026-12-10T00:00:00Z"`

	listener := bufconn.Listen(1024 * 1024)
	srv := grpc.NewServer()
	backend := &recordingLoggingServer{requests: make(chan *logpb.ListLogEntriesRequest, 2)}
	logpb.RegisterLoggingServiceV2Server(srv, backend)
	go func() { _ = srv.Serve(listener) }()
	t.Cleanup(srv.Stop)
	conn, err := grpc.NewClient("passthrough:///logging", grpc.WithTransportCredentials(insecure.NewCredentials()),
		grpc.WithContextDialer(func(ctx context.Context, _ string) (net.Conn, error) {
			return listener.DialContext(ctx)
		}))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = conn.Close() })

	for _, tc := range []struct {
		name string
		view string
		want string
		deny bool
	}{
		{name: "existing project mode", want: "projects/" + project},
		{name: "only the view", view: view, want: view},
		{name: "denied view never widens query scope", view: view, want: view, deny: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()
			source, err := New(ctx, project, tc.view, option.WithGRPCConn(conn))
			if err != nil {
				t.Fatal(err)
			}
			query, wantCode := filter, codes.OK
			if tc.deny {
				query, wantCode = deniedFilter, codes.PermissionDenied
			}
			if _, err := source.Entries(ctx, query); status.Code(err) != wantCode {
				t.Fatalf("query error = %v, want %v", err, wantCode)
			}
			select {
			case req := <-backend.requests:
				if !slices.Equal(req.GetResourceNames(), []string{tc.want}) || req.GetFilter() != query ||
					req.GetOrderBy() != "timestamp desc" {
					t.Errorf("wrong query: %v", req)
				}
			case <-ctx.Done():
				t.Fatal("no request received")
			}
			select {
			case req := <-backend.requests:
				t.Errorf("unexpected extra query: %v", req)
			default:
			}
		})
	}
}

func TestNewRejectsInvalidLogView(t *testing.T) {
	for _, view := range []string{
		"projects/test-project",
		"projects/other-project/locations/global/buckets/_Default/views/tekton-ee-cd",
		"projects/test-project/locations/global/buckets/_Default/views/",
		"projects/test-project/locations/../buckets/_Default/views/tekton-ee-cd",
	} {
		t.Run(view, func(t *testing.T) {
			if _, err := New(t.Context(), "test-project", view, option.WithoutAuthentication()); err == nil {
				t.Fatal("accepted invalid log view")
			}
		})
	}
}

type fakeIterator struct {
	payloads []any
	err      error
	i        int
}

func (f *fakeIterator) Next() (any, error) {
	if f.err != nil && f.i == len(f.payloads) {
		return nil, f.err
	}
	if f.i >= len(f.payloads) {
		return nil, iterator.Done
	}
	p := f.payloads[f.i]
	f.i++
	return p, nil
}

func TestCollect(t *testing.T) {
	t.Run("payloads in source order", func(t *testing.T) {
		it := &fakeIterator{payloads: []any{"newest", map[string]any{"message": "older"}}}
		got, err := collect(context.Background(), it)
		if err != nil {
			t.Fatalf("collect: %v", err)
		}
		if len(got) != 2 || got[0] != "newest" {
			t.Fatalf("unexpected payloads: %#v", got)
		}
	})

	t.Run("empty", func(t *testing.T) {
		got, err := collect(context.Background(), &fakeIterator{})
		if err != nil || len(got) != 0 {
			t.Fatalf("got %#v, %v", got, err)
		}
	})

	t.Run("iterator error", func(t *testing.T) {
		boom := errors.New("boom")
		_, err := collect(context.Background(), &fakeIterator{payloads: []any{"a"}, err: boom})
		if !errors.Is(err, boom) {
			t.Fatalf("err = %v, want %v", err, boom)
		}
	})

	t.Run("context cancellation wins", func(t *testing.T) {
		ctx, cancel := context.WithCancel(context.Background())
		cancel()
		if _, err := collect(ctx, &fakeIterator{payloads: []any{"a"}}); err == nil {
			t.Fatal("expected an error for a cancelled context")
		}
	})
}

func TestSourceDelegation(t *testing.T) {
	var gotFilter string
	closed := false
	s := &Source{
		fetch: func(_ context.Context, filter string) ([]any, error) {
			gotFilter = filter
			return []any{"x"}, nil
		},
		close: func() error { closed = true; return nil },
	}

	payloads, err := s.Entries(context.Background(), `resource.type="k8s_container"`)
	if err != nil || len(payloads) != 1 || gotFilter == "" {
		t.Fatalf("Entries = %#v, %v; filter = %q", payloads, err, gotFilter)
	}
	if err := s.Close(); err != nil || !closed {
		t.Fatalf("Close = %v, closed = %v", err, closed)
	}
}

func TestParseNamespaces(t *testing.T) {
	cases := []struct {
		in   string
		want []string
	}{
		{"", nil},
		{"ee-cd", []string{"ee-cd"}},
		{" ee-cd , ee-qa ", []string{"ee-cd", "ee-qa"}},
		{"ee-cd,,ee-qa", []string{"ee-cd", "ee-qa"}},
	}
	for _, tc := range cases {
		got := ParseNamespaces(tc.in)
		if len(got) != len(tc.want) {
			t.Fatalf("ParseNamespaces(%q) = %#v, want %#v", tc.in, got, tc.want)
		}
		for i := range tc.want {
			if got[i] != tc.want[i] {
				t.Fatalf("ParseNamespaces(%q) = %#v, want %#v", tc.in, got, tc.want)
			}
		}
	}
}
