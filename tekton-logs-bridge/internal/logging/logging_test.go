package logging

import (
	"context"
	"errors"
	"testing"

	"google.golang.org/api/iterator"
)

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
		{"builds", []string{"builds"}},
		{" builds , qa-builds ", []string{"builds", "qa-builds"}},
		{"builds,,qa-builds", []string{"builds", "qa-builds"}},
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
