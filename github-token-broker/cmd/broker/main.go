package main

import (
	"context"
	"crypto/tls"
	"flag"
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/management"
	"log/slog"
	"net/http"
	"os"
	"os/signal"
	"strconv"
	"strings"
	"syscall"
	"time"

	goahttp "goa.design/goa/v3/http"

	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/authn"
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/cache"
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/config"
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/githubapp"
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/metrics"
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/ratelimit"
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/server"
	tokenserver "github.com/PingCAP-QE/ee-apps/github-token-broker/internal/service/gen/http/token/server"
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/service/gen/token"
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/service/impl"
)

func main() {
	configPath := flag.String("config", envOrDefault("BROKER_CONFIG", "/etc/github-token-broker/config.yaml"), "path to the configuration file")
	diagnostics := flag.Bool("diagnostics", false, "run only the GCP diagnostic service")
	flag.Parse()

	logger := newLogger()
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()
	proof := os.Getenv("BROKER_READ_PROOF")
	if *diagnostics {
		if runDiagnostics(ctx, proof) != nil {
			logger.Error("diagnostic service failed")
			os.Exit(1)
		}
		return
	}
	store, err := config.NewStore(*configPath, logger)
	if err != nil {
		logger.Error("failed to load configuration", "error", err)
		os.Exit(1)
	}
	cfg := store.Current()

	minter, err := githubapp.New(cfg.GitHub.AppID, cfg.GitHub.PrivateKeyPath, cfg.GitHub.APIURL, cfg.GitHub.RequestTimeout)
	if err != nil {
		logger.Error("failed to initialise github app client", "error", err)
		os.Exit(1)
	}
	reviewer, err := authn.New(cfg.Auth.KubernetesAPIURL, cfg.Auth.TokenFile, cfg.Auth.CAFile, cfg.Auth.RequestTimeout)
	if err != nil {
		logger.Error("failed to initialise token reviewer", "error", err)
		os.Exit(1)
	}
	brokerMetrics, err := metrics.New()
	if err != nil {
		logger.Error("failed to initialise metrics", "error", err)
		os.Exit(1)
	}

	tokenCache := cache.New(cfg.Cache.TTLMargin, cfg.Cache.MaxEntries)
	tokenCache.SetMinRemaining(cfg.Cache.MinRemaining)
	tokenService := impl.NewToken(impl.TokenOptions{
		Config:    store,
		Minter:    minter,
		Cache:     tokenCache,
		Metrics:   brokerMetrics,
		Logger:    logger,
		Readiness: reviewer.Ready,
	})
	endpoints := token.NewEndpoints(tokenService)

	mux := goahttp.NewMuxer()
	tokenServer := tokenserver.New(endpoints, mux, goahttp.RequestDecoder, goahttp.ResponseEncoder, nil, nil)
	tokenserver.Mount(mux, tokenServer)

	limiter := ratelimit.New(cfg.RateLimit.PerMinute)
	middleware := server.NewMiddleware(reviewer, limiter, store, brokerMetrics, logger)
	handler := middleware.Wrap(mux)
	root := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/metrics" {
			brokerMetrics.Handler().ServeHTTP(w, r)
			return
		}
		handler.ServeHTTP(w, r)
	})

	var reader http.Handler
	if os.Getenv("BROKER_READ_ENABLED") == "true" {
		instance := os.Getenv("BROKER_INSTANCE")
		if len(proof) < 32 || instance == "" {
			logger.Error("missing reader configuration")
			os.Exit(1)
		}
		reader = management.Reader(store, instance, proof)
	}

	if !cfg.Reload.Disabled {
		go store.Watch(ctx, cfg.Reload.Interval)
	}

	if err := server.ServeWithReader(ctx, cfg.Server, root, reader, logger); err != nil {
		logger.Error("broker server failed", "error", err)
		os.Exit(1)
	}
	logger.Info("github-token-broker stopped")
}

func newLogger() *slog.Logger {
	level := slog.LevelInfo
	switch strings.ToLower(os.Getenv("LOG_LEVEL")) {
	case "debug":
		level = slog.LevelDebug
	case "warn":
		level = slog.LevelWarn
	case "error":
		level = slog.LevelError
	}
	return slog.New(slog.NewJSONHandler(os.Stdout, &slog.HandlerOptions{Level: level}))
}

func envOrDefault(key, fallback string) string {
	if value := strings.TrimSpace(os.Getenv(key)); value != "" {
		return value
	}
	return fallback
}

// runDiagnostics runs in a separate workload, without initializing the issuer.
func runDiagnostics(ctx context.Context, proof string) error {
	audience := os.Getenv("GOOGLE_AUDIENCE")
	expected, err := strconv.Atoi(os.Getenv("EXPECTED_REPLICAS"))
	if err != nil || audience == "" || len(proof) < 32 {
		return http.ErrServerClosed
	}
	cluster, err := management.Cluster(proof, expected, "/etc/broker-ca/ca.crt")
	if err != nil {
		return err
	}
	handler := management.Gateway(management.Google(ctx, audience), cluster)
	load := func(*tls.ClientHelloInfo) (*tls.Certificate, error) {
		pair, err := tls.LoadX509KeyPair("/etc/diagnostic-tls/tls.crt", "/etc/diagnostic-tls/tls.key")
		return &pair, err
	}
	if _, err := load(nil); err != nil {
		return err
	}
	srv := &http.Server{Addr: ":9443", Handler: handler, ReadTimeout: 10 * time.Second, WriteTimeout: 15 * time.Second, IdleTimeout: time.Minute, TLSConfig: &tls.Config{MinVersion: tls.VersionTLS12, GetCertificate: load}}
	go func() { <-ctx.Done(); _ = srv.Close() }()
	if err := srv.ListenAndServeTLS("", ""); err != http.ErrServerClosed {
		return err
	}
	return nil
}
