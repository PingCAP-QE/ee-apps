// Package logging adapts Cloud Logging to the payload stream the HTTP handler
// consumes. It is deliberately thin: the filter semantics live in the server
// package, and the iterator loop lives here so it can be tested without GCP.
package logging

import (
	"context"
	"errors"
	"fmt"
	"regexp"
	"strings"

	"cloud.google.com/go/logging/logadmin"
	"google.golang.org/api/iterator"
	"google.golang.org/api/option"
)

// Source reads log entries from Cloud Logging.
//
// fetch and close are fields rather than methods so tests can exercise the
// delegation without a GCP client; New is the only place that talks to GCP.
type Source struct {
	fetch func(ctx context.Context, filter string) ([]any, error)
	close func() error
}

var logViewResource = regexp.MustCompile(`^projects/([A-Za-z0-9_-]+)/locations/[A-Za-z0-9_-]+/buckets/[A-Za-z0-9_-]+/views/[A-Za-z0-9_-]+$`)

// New creates a Cloud Logging reader with application default credentials.
// When view is set, requests target that view exclusively.
func New(ctx context.Context, project, view string, clientOptions ...option.ClientOption) (*Source, error) {
	if view != "" {
		match := logViewResource.FindStringSubmatch(view)
		if match == nil || match[1] != project {
			return nil, fmt.Errorf("-log-view must be a full Cloud Logging view resource within -project=%s", project)
		}
	}
	client, err := logadmin.NewClient(ctx, project, clientOptions...)
	if err != nil {
		return nil, err
	}
	return &Source{
		fetch: func(ctx context.Context, filter string) ([]any, error) {
			options := []logadmin.EntriesOption{logadmin.Filter(filter), logadmin.NewestFirst()}
			if view != "" {
				options = append(options, logadmin.ResourceNames([]string{view}))
			}
			return collect(ctx, entryIterator{it: client.Entries(ctx, options...)})
		},
		close: client.Close,
	}, nil
}

// Entries returns the matching payloads newest first. It stops at the first
// error, including context cancellation, rather than returning partial data.
func (s *Source) Entries(ctx context.Context, filter string) ([]any, error) {
	return s.fetch(ctx, filter)
}

// Close releases the underlying gRPC connection.
func (s *Source) Close() error {
	return s.close()
}

// payloadIterator is the subset of *logadmin.EntryIterator collect needs.
type payloadIterator interface {
	Next() (any, error)
}

type entryIterator struct {
	it *logadmin.EntryIterator
}

func (e entryIterator) Next() (any, error) {
	entry, err := e.it.Next()
	if err != nil {
		return nil, err
	}
	return entry.Payload, nil
}

func collect(ctx context.Context, it payloadIterator) ([]any, error) {
	var payloads []any
	for {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		payload, err := it.Next()
		if errors.Is(err, iterator.Done) {
			return payloads, nil
		}
		if err != nil {
			return nil, err
		}
		payloads = append(payloads, payload)
	}
}

// ParseNamespaces turns the -allow-namespaces flag into a list, dropping empty
// entries so a stray comma does not widen or narrow the allow list.
func ParseNamespaces(value string) []string {
	if strings.TrimSpace(value) == "" {
		return nil
	}
	var namespaces []string
	for _, part := range strings.Split(value, ",") {
		if ns := strings.TrimSpace(part); ns != "" {
			namespaces = append(namespaces, ns)
		}
	}
	return namespaces
}
