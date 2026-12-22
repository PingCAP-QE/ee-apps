package main

import (
	"context"
	"crypto/tls"
	"errors"
	"flag"
	"fmt"
	"net"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"syscall"
	"time"

	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/catalog"
	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/credentials"
	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/onboarding"
)

func main() {
	configPath := flag.String("config", "config.json", "operator-approved registration configuration")
	ledgerPath := flag.String("ledger", "/var/lib/gsa-broker/ledger", "private single-writer persistent ledger directory")
	interval := flag.Duration("interval", time.Minute, "reconciliation interval (at least 10s)")
	once := flag.Bool("once", false, "reconcile once and exit")
	listen := flag.String("credential-listen", "", "optional internal HTTPS credential listener; empty disables it")
	catalogAudience := flag.String("catalog-audience", os.Getenv("GSA_CATALOG_AUDIENCE"), "Google OAuth client ID for the optional EE Portal directory")
	policy := flag.String("credential-policy", "", "relay and original caller allowlist JSON")
	certFile := flag.String("credential-tls-cert", "", "internal service TLS certificate")
	keyFile := flag.String("credential-tls-key", "", "internal service TLS private key")
	flag.Parse()
	if *interval < 10*time.Second {
		fmt.Fprintln(os.Stderr, "interval_too_short")
		os.Exit(1)
	}
	if *listen != "" && *interval > credentials.MaxReconcileInterval {
		fmt.Fprintln(os.Stderr, "credential_interval_too_long")
		os.Exit(1)
	}
	if *catalogAudience != "" && *listen == "" {
		fmt.Fprintln(os.Stderr, "catalog_requires_https_listener")
		os.Exit(1)
	}
	store, err := onboarding.OpenStore(*ledgerPath)
	if err != nil {
		fmt.Fprintln(os.Stderr, "ledger_unavailable")
		os.Exit(1)
	}
	defer store.Close()
	ctx, cancel := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer cancel()
	if *listen != "" {
		if *once || *policy == "" || *certFile == "" || *keyFile == "" {
			fmt.Fprintln(os.Stderr, "invalid_credential_listener_config")
			os.Exit(1)
		}
		reviewer, err := credentials.NewKubernetesReviewer()
		if err != nil {
			fmt.Fprintln(os.Stderr, "credential_auth_unavailable")
			os.Exit(1)
		}
		getCert := func(*tls.ClientHelloInfo) (*tls.Certificate, error) {
			cert, err := tls.LoadX509KeyPair(*certFile, *keyFile)
			return &cert, err
		}
		if _, err := getCert(nil); err != nil {
			fmt.Fprintln(os.Stderr, "credential_tls_unavailable")
			os.Exit(1)
		}
		listener, err := net.Listen("tcp", *listen)
		if err != nil {
			fmt.Fprintln(os.Stderr, "credential_listener_unavailable")
			os.Exit(1)
		}
		ledger := filepath.Join(*ledgerPath, "ledger.json")
		credentialHandler := credentials.NewHandler(credentials.Options{
			SnapshotGuard: store.SnapshotGuard(), ConfigFile: *configPath, LedgerFile: ledger, PolicyFile: *policy, Reviewer: reviewer,
		})
		handler := credentialHandler
		if *catalogAudience != "" {
			catalogHandler := catalog.NewHandler(catalog.Options{
				ConfigFile: *configPath, LedgerFile: ledger, VerifySubject: catalog.GoogleSubject(ctx, *catalogAudience),
			})
			handler = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path == catalog.Path {
					catalogHandler.ServeHTTP(w, r)
					return
				}
				credentialHandler.ServeHTTP(w, r)
			})
		}
		server := &http.Server{Handler: handler, ReadHeaderTimeout: 5 * time.Second, ReadTimeout: 10 * time.Second, WriteTimeout: 30 * time.Second, IdleTimeout: 30 * time.Second, MaxHeaderBytes: 32768}
		go func() {
			if err := server.Serve(tls.NewListener(listener, &tls.Config{MinVersion: tls.VersionTLS12, GetCertificate: getCert})); err != nil && !errors.Is(err, http.ErrServerClosed) {
				fmt.Fprintln(os.Stderr, "credential_listener_stopped")
				cancel()
			}
		}()
		defer func() {
			shutdown, stop := context.WithTimeout(context.Background(), 5*time.Second)
			defer stop()
			server.Shutdown(shutdown)
		}()
	}
	exitCode := 0
	for {
		cfg, err := onboarding.LoadConfig(*configPath)
		if err == nil {
			var controller *onboarding.Controller
			controller, err = onboarding.NewController(cfg, store)
			if err == nil {
				err = controller.ReconcileAll(ctx)
			}
		}
		if err != nil {
			// No advisory identifiers, credential paths, response bodies or tokens
			// are written to the potentially shared process log.
			fmt.Fprintln(os.Stderr, "reconciliation_incomplete; inspect restricted ledger")
			exitCode = 1
		}
		if *once || errors.Is(err, onboarding.ErrLedgerPersistence) {
			break
		}
		timer := time.NewTimer(*interval)
		select {
		case <-ctx.Done():
			timer.Stop()
			return
		case <-timer.C:
		}
	}
	if exitCode != 0 {
		store.Close()
		os.Exit(exitCode)
	}
}
