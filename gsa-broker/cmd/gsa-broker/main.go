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
	"strings"
	"syscall"
	"time"

	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/credentials"
	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/onboarding"
	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/registrations"
)

func main() {
	configPath := flag.String("config", "config.json", "operator-approved registration configuration")
	ledgerPath := flag.String("ledger", "/var/lib/gsa-broker/ledger", "private single-writer persistent ledger directory")
	interval := flag.Duration("interval", time.Minute, "reconciliation interval (at least 10s)")
	once := flag.Bool("once", false, "reconcile once and exit")
	listen := flag.String("credential-listen", "", "optional internal HTTPS credential listener; empty disables it")
	policy := flag.String("credential-policy", "", "relay and original caller allowlist JSON")
	certFile := flag.String("credential-tls-cert", "", "internal service TLS certificate")
	keyFile := flag.String("credential-tls-key", "", "internal service TLS private key")
	registrationFile := flag.String("registration-file", "", "opt-in desired registry file next to the persistent ledger")
	registrationPolicy := flag.String("registration-policy", "", "management principal/upstream policy JSON")
	importRegistrations := flag.Bool("import-registrations", false, "offline create-only import from legacy config; makes no GitHub changes")
	flag.Parse()
	if (*registrationFile == "" && (*registrationPolicy != "" || *importRegistrations)) ||
		(*importRegistrations && (*listen != "" || *once || *registrationPolicy != "")) ||
		(*registrationFile != "" && !*importRegistrations && (*listen == "" || *registrationPolicy == "")) {
		fmt.Fprintln(os.Stderr, "invalid_registration_api_config")
		os.Exit(1)
	}
	if *registrationFile != "" {
		if _, err := onboarding.RegistryPath(*ledgerPath, *registrationFile); err != nil {
			fmt.Fprintln(os.Stderr, "invalid_registration_api_config")
			os.Exit(1)
		}
	}
	if *interval < 10*time.Second {
		fmt.Fprintln(os.Stderr, "interval_too_short")
		os.Exit(1)
	}
	if *listen != "" && *interval > credentials.MaxReconcileInterval {
		fmt.Fprintln(os.Stderr, "credential_interval_too_long")
		os.Exit(1)
	}
	store, err := onboarding.OpenStore(*ledgerPath)
	if err != nil {
		fmt.Fprintln(os.Stderr, "ledger_unavailable")
		os.Exit(1)
	}
	defer store.Close()
	if *importRegistrations {
		cfg, err := onboarding.LoadConfig(*configPath)
		if err == nil {
			err = onboarding.ImportRegistry(cfg, store, *registrationFile)
		}
		if err != nil {
			fmt.Fprintln(os.Stderr, "registration_import_failed")
			os.Exit(1)
		}
		fmt.Println("registrations_imported")
		return
	}
	loadConfig := onboarding.LoadConfig
	var registry *onboarding.Registry
	if *registrationFile != "" {
		registry, err = onboarding.OpenRegistry(*ledgerPath, *registrationFile)
		if err == nil {
			_, err = registry.LoadConfig(*configPath)
		}
		if err == nil {
			_, err = registrations.ReadPolicy(*registrationPolicy)
		}
		if err != nil {
			fmt.Fprintln(os.Stderr, "registration_api_unavailable")
			os.Exit(1)
		}
		loadConfig = registry.LoadConfig
	}
	ctx, cancel := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer cancel()
	wake := make(chan struct{}, 1)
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
		credentialOptions := credentials.Options{ConfigFile: *configPath, LedgerFile: filepath.Join(*ledgerPath, "ledger.json"), PolicyFile: *policy, Reviewer: reviewer, LoadConfig: loadConfig}
		if registry != nil {
			credentialOptions.AuthorizationLease = registry.Lease
		}
		var handler http.Handler = credentials.NewHandler(credentialOptions)
		if registry != nil {
			credentialHandler := handler
			management := registrations.NewHandler(registrations.Options{
				Registry: registry, ConfigFile: *configPath, LedgerFile: filepath.Join(*ledgerPath, "ledger.json"), PolicyFile: *registrationPolicy, Reviewer: reviewer,
				Changed: func() {
					select {
					case wake <- struct{}{}:
					default:
					}
				}, Fatal: cancel,
			})
			handler = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if strings.HasPrefix(r.URL.Path, "/v1/registrations") {
					management.ServeHTTP(w, r)
				} else {
					credentialHandler.ServeHTTP(w, r)
				}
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
		cfg, err := loadConfig(*configPath)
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
		case <-wake:
			timer.Stop()
		}
	}
	if exitCode != 0 {
		store.Close()
		os.Exit(exitCode)
	}
}
