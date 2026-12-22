package main

import (
	"context"
	"crypto/tls"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"reflect"
	"syscall"
	"time"

	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/catalog"
	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/credentials"
	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/management"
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
	managementListen := flag.String("management-listen", "", "optional read-only HTTPS address")
	managementCert := flag.String("management-tls-cert", "", "management service certificate")
	managementKey := flag.String("management-tls-key", "", "management TLS private key")
	pilot := flag.String("management-reader", "", "approved Workspace email")
	audience := flag.String("management-audience", "", "Google OAuth client ID")
	upstream := flag.Int64("management-upstream", 0, "one approved upstream repository ID")
	flag.Parse()
	if *managementListen != "" && (*once || *managementListen == *listen || *managementListen == *catalogListen || *managementCert == "" || *managementKey == "" || *pilot == "" || *audience == "" || *upstream <= 0) {
		fmt.Fprintln(os.Stderr, "invalid_management_listener_config")
		os.Exit(1)
	}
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
		handler := catalog.NewHandler(catalog.Options{
			ConfigFile: *configPath, LedgerFile: ledger,
		})
		stop, err := runHTTPS(*catalogListen, handler, getCert, cancel, "catalog")
		if err != nil {
			fmt.Fprintln(os.Stderr, "catalog_listener_unavailable")
			os.Exit(1)
		}
		defer stop()
	}
	var snapshots management.Snapshots
	if *managementListen != "" {
		handler := management.Handler(&snapshots, *pilot, management.Google(ctx, *audience))
		srv := managementServer(handler)
		cfg := &tls.Config{MinVersion: tls.VersionTLS12, GetCertificate: func(*tls.ClientHelloInfo) (*tls.Certificate, error) {
			cert, err := tls.LoadX509KeyPair(*managementCert, *managementKey)
			return &cert, err
		}}
		// A management bind failure must not take credential issuance offline.
		go func() {
			ln, err := tls.Listen("tcp", *managementListen, cfg)
			if err != nil {
				fmt.Fprintln(os.Stderr, "management_listener_unavailable")
				return
			}
			if err = srv.Serve(ln); err != nil && !errors.Is(err, http.ErrServerClosed) {
				fmt.Fprintln(os.Stderr, "management_listener_stopped")
			}
		}()
		defer srv.Close()
	}
	var last onboarding.Config
	exitCode := 0
	for {
		cfg, err := onboarding.LoadConfig(*configPath)
		if *managementListen != "" {
			invalidateChanged(&snapshots, last, cfg)
			last = cfg
		}
		var controller *onboarding.Controller
		if err == nil {
			controller, err = onboarding.NewController(cfg, store)
			if err == nil {
				err = controller.ReconcileAll(ctx)
			}
		}
		if *managementListen != "" {
			// Project on the sole writer goroutine. Never publish an uncommitted
			// round or keep serving an earlier policy after a failed reload.
			var next *onboarding.Snapshot
			if controller != nil && !errors.Is(err, onboarding.ErrLedgerPersistence) {
				next = store.Project(cfg, *upstream, time.Now(), err != nil)
			}
			snapshots.Store(next)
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

func invalidateChanged(s *management.Snapshots, old, next onboarding.Config) {
	if !reflect.DeepEqual(old, next) {
		s.Store(nil)
	}
}

func managementServer(handler http.Handler) *http.Server {
	// Handshake errors may contain certificate paths and untrusted text.
	return &http.Server{Handler: handler, ErrorLog: log.New(io.Discard, "", 0), ReadHeaderTimeout: 5 * time.Second, ReadTimeout: 10 * time.Second, WriteTimeout: 15 * time.Second, IdleTimeout: 30 * time.Second, MaxHeaderBytes: 32768}
}
