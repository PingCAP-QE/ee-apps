// Command tekton-logs-bridge serves Tekton Dashboard step logs after the
// TaskRun pod is gone.
//
// The Dashboard is configured with --external-logs=<base>, which is a
// Cloud Logging-backed implementation of
//
//	GET <base>/{namespace}/{pod}/{container}
//
// so a finished run keeps its logs on the detail page instead of
// "Unable to fetch logs". See README.md for the contract and IAM.
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"log"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"

	"github.com/PingCAP-QE/ee-apps/tekton-logs-bridge/internal/logging"
	"github.com/PingCAP-QE/ee-apps/tekton-logs-bridge/internal/server"
)

func main() {
	var (
		addr       = flag.String("addr", ":8080", "listen address")
		project    = flag.String("project", "", "GCP project that holds the logs (required)")
		logView    = flag.String("log-view", "", "full Cloud Logging view resource; when set, only query that view")
		lookback   = flag.Duration("lookback", 7*24*time.Hour, "only search logs newer than this")
		maxBytes   = flag.Int("max-bytes", 8<<20, "max response size in bytes; 0 means unlimited")
		allowLists = flag.String("allow-namespaces", "", "comma-separated namespaces the bridge may read; empty allows all")
	)
	flag.Parse()

	if *project == "" {
		fmt.Fprintln(os.Stderr, "tekton-logs-bridge: -project is required")
		os.Exit(2)
	}

	if err := run(*addr, *project, *logView, *lookback, *maxBytes, *allowLists); err != nil {
		log.Fatal(err)
	}
}

func run(addr, project, logView string, lookback time.Duration, maxBytes int, allowNamespaces string) error {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	source, err := logging.New(ctx, project, logView)
	if err != nil {
		return fmt.Errorf("cloud logging client: %w", err)
	}
	defer source.Close()

	handler, err := server.New(server.Options{
		Source:          source,
		Lookback:        lookback,
		MaxBytes:        maxBytes,
		AllowNamespaces: logging.ParseNamespaces(allowNamespaces),
	})
	if err != nil {
		return err
	}

	srv := &http.Server{
		Addr:              addr,
		Handler:           handler,
		ReadHeaderTimeout: 10 * time.Second,
	}

	errCh := make(chan error, 1)
	go func() {
		log.Printf("listening on %s (project=%s, log-view=%q, lookback=%s, max-bytes=%d)", addr, project, logView, lookback, maxBytes)
		errCh <- srv.ListenAndServe()
	}()

	select {
	case err := <-errCh:
		if errors.Is(err, http.ErrServerClosed) {
			return nil
		}
		return err
	case <-ctx.Done():
		shutdownCtx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		return srv.Shutdown(shutdownCtx)
	}
}
