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
	catalogListen := flag.String("catalog-listen", os.Getenv("GSA_CATALOG_LISTEN"), "optional internal HTTPS advisory catalog listener")
	policy := flag.String("credential-policy", "", "relay and original caller allowlist JSON")
	certFile := flag.String("credential-tls-cert", "", "internal service TLS certificate")
	keyFile := flag.String("credential-tls-key", "", "internal service TLS private key")
	flag.Parse()
	if *interval < 10*time.Second {
		fmt.Fprintln(os.Stderr, "interval_too_short")
		os.Exit(1)
	}
	serveAPI := *listen != "" || *catalogListen != ""
	if *listen != "" && *interval > credentials.MaxReconcileInterval {
		fmt.Fprintln(os.Stderr, "credential_interval_too_long")
		os.Exit(1)
	}
	if *catalogListen != "" && *interval > credentials.MaxReconcileInterval {
		fmt.Fprintln(os.Stderr, "catalog_interval_too_long")
		os.Exit(1)
	}
	if (serveAPI && (*once || *certFile == "" || *keyFile == "")) || (*listen != "" && *policy == "") {
		fmt.Fprintln(os.Stderr, "invalid_https_listener_config")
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
	ledger := filepath.Join(*ledgerPath, "ledger.json")
	getCert := func(*tls.ClientHelloInfo) (*tls.Certificate, error) {
		cert, err := tls.LoadX509KeyPair(*certFile, *keyFile)
		return &cert, err
	}
	if serveAPI {
		if _, err := getCert(nil); err != nil {
			fmt.Fprintln(os.Stderr, "listener_tls_unavailable")
			os.Exit(1)
		}
	}
	if *listen != "" {
		reviewer, err := credentials.NewKubernetesReviewer()
		if err != nil {
			fmt.Fprintln(os.Stderr, "credential_auth_unavailable")
			os.Exit(1)
		}
		handler := credentials.NewHandler(credentials.Options{
			SnapshotGuard: store.SnapshotGuard(), ConfigFile: *configPath, LedgerFile: ledger, PolicyFile: *policy, Reviewer: reviewer,
		})
		stop, err := runHTTPS(*listen, handler, getCert, cancel, "credential")
		if err != nil {
			fmt.Fprintln(os.Stderr, "credential_listener_unavailable")
			os.Exit(1)
		}
		defer stop()
	}
	if *catalogListen != "" {
		mux := http.NewServeMux()
		mux.Handle("GET /v1/upstreams/{upstream}/advisory-forks", catalog.NewHandler(catalog.Options{
			ConfigFile: *configPath, LedgerFile: ledger,
		}))
		stop, err := runHTTPS(*catalogListen, mux, getCert, cancel, "catalog")
		if err != nil {
			fmt.Fprintln(os.Stderr, "catalog_listener_unavailable")
			os.Exit(1)
		}
		defer stop()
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

func runHTTPS(address string, handler http.Handler, getCert func(*tls.ClientHelloInfo) (*tls.Certificate, error), cancel context.CancelFunc, name string) (func(), error) {
	listener, err := net.Listen("tcp", address)
	if err != nil {
		return nil, err
	}
	server := &http.Server{
		Handler: handler, ReadHeaderTimeout: 5 * time.Second, ReadTimeout: 10 * time.Second,
		WriteTimeout: 30 * time.Second, IdleTimeout: 30 * time.Second, MaxHeaderBytes: 32768,
	}
	go func() {
		if err := server.Serve(tls.NewListener(listener, &tls.Config{MinVersion: tls.VersionTLS12, GetCertificate: getCert})); err != nil && !errors.Is(err, http.ErrServerClosed) {
			fmt.Fprintln(os.Stderr, name+"_listener_stopped")
			cancel()
		}
	}()
	return func() {
		shutdown, stop := context.WithTimeout(context.Background(), 5*time.Second)
		defer stop()
		_ = server.Shutdown(shutdown)
	}, nil
}
