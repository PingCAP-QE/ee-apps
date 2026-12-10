package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/signal"
	"strconv"
	"sync"
	"syscall"
	"time"

	"github.com/go-co-op/gocron/v2"
	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/promhttp"
	"github.com/rs/zerolog"
	"goa.design/clue/debug"
	"goa.design/clue/log"

	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/artifact"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/devbuild"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/hotfix"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/publish"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/tidbcloud"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/impl"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/config"
)

// reloader is an interface for services that support config hot-reload.
type reloader interface {
	Reload(cfg *config.Service)
}

func main() {
	// Define command line flags, add any other flag required to configure the
	// service.
	var (
		hostF       = flag.String("host", "development", "Server host (valid values: development, product)")
		domainF     = flag.String("domain", "", "Host domain name (overrides host domain specified in service design)")
		httpPortF   = flag.String("http-port", "", "HTTP port (overrides host HTTP port specified in service design)")
		secureF     = flag.Bool("secure", false, "Use secure scheme (https or grpcs)")
		dbgF        = flag.Bool("debug", false, "Log request and response bodies")
		configFile  = flag.String("config", "config.yaml", "Path to config file")
		metricsAddr = flag.String("metrics-addr", "", "Address for the /metrics endpoint, empty disables it")
	)
	flag.Parse()

	// Setup logger. Replace logger with your own log package of choice.
	format := log.FormatJSON
	if log.IsTerminal() {
		format = log.FormatTerminal
	}
	ctx := log.Context(context.Background(), log.WithFormat(format))
	if *dbgF {
		ctx = log.Context(ctx, log.WithDebug())
		log.Debugf(ctx, "debug logs enabled")
	}
	log.Print(ctx, log.KV{K: "http-port", V: *httpPortF})

	// Only enable the listener behind an ingress policy restricted to the Gateway.
	var browserCreatePort uint64
	if port := os.Getenv("TIBUILD_BROWSER_CREATE_PORT"); port != "" {
		var err error
		browserCreatePort, err = strconv.ParseUint(port, 10, 16)
		if err != nil || browserCreatePort == 0 {
			log.Fatalf(ctx, errors.New("expected a TCP port between 1 and 65535"), "invalid TIBUILD_BROWSER_CREATE_PORT")
		}
	}

	// Load configuration with hot-reload support.
	metricsRegistry := prometheus.NewRegistry()
	cfg, err := loadConfig(*configFile, metricsRegistry)
	if err != nil {
		log.Fatalf(ctx, err, "failed to load configuration")
	}

	// Initialize the services.
	var (
		artifactSvc  artifact.Service
		devbuildSvc  devbuild.Service
		hotfixSvc    hotfix.Service
		publishSvc   publish.Service
		tidbcloudSvc tidbcloud.Service
	)
	{
		logLevel := zerolog.InfoLevel
		if *dbgF {
			logLevel = zerolog.DebugLevel
		}
		zerolog.SetGlobalLevel(logLevel)
		{
			logger := zerolog.New(os.Stderr).With().Timestamp().Str("service", artifact.ServiceName).Logger()
			artifactSvc = impl.NewArtifact(&logger, cfg.Get())
			if artifactSvc == nil {
				log.Fatalf(ctx, errors.New("failed to initialize artifact service"), "please check the configuration")
			}

			// Register artifact config hot-reload handler.
			if r, ok := artifactSvc.(reloader); ok {
				cfg.OnReload(func(newCfg *config.Service) { r.Reload(newCfg) })
			}
		}
		{
			logger := zerolog.New(os.Stderr).With().Timestamp().Str("service", devbuild.ServiceName).Logger()
			devbuildSvc = impl.NewDevbuild(&logger, cfg.Get(), metricsRegistry)
			if devbuildSvc == nil {
				log.Fatalf(ctx, errors.New("failed to initialize devbuild service"), "please check the configuration")
			}

			// Register devbuild config hot-reload handler.
			if r, ok := devbuildSvc.(reloader); ok {
				cfg.OnReload(func(newCfg *config.Service) { r.Reload(newCfg) })
			}

			// Start Tekton reconciler
			initialCfg := cfg.Get()
			if initialCfg.Tekton.APIBaseURL() != "" {
				interval := 1 * time.Minute // default
				if initialCfg.Tekton.ReconcilerInterval != "" {
					if d, err := time.ParseDuration(initialCfg.Tekton.ReconcilerInterval); err == nil {
						interval = d
					} else {
						log.Fatalf(ctx, err, "invalid reconciler_interval: %s", initialCfg.Tekton.ReconcilerInterval)
					}
				}

				s, err := gocron.NewScheduler()
				if err != nil {
					log.Fatalf(ctx, err, "failed to create scheduler")
				}

				_, err = s.NewJob(
					gocron.DurationJob(interval),
					gocron.NewTask(func() {
						if reconciler, ok := devbuildSvc.(interface{ Reconcile(context.Context) }); ok {
							reconciler.Reconcile(context.Background())
						}
					}),
					gocron.WithSingletonMode(gocron.LimitModeReschedule),
				)
				if err != nil {
					log.Fatalf(ctx, err, "failed to add reconciler job")
				}

				s.Start()
				defer func() { _ = s.Shutdown() }()

				logger.Info().Dur("interval", interval).Msg("started tekton reconciler")
			}
		}
		{
			logger := zerolog.New(os.Stderr).With().Timestamp().Str("service", hotfix.ServiceName).Logger()
			ghClient := impl.NewGitHubClientWithConfig(cfg.Get().Github)
			hotfixSvc = impl.NewHotfix(&logger, ghClient, cfg.Get())

			// Register hotfix config hot-reload handler.
			if r, ok := hotfixSvc.(reloader); ok {
				cfg.OnReload(func(newCfg *config.Service) { r.Reload(newCfg) })
			}
		}
		{
			logger := zerolog.New(os.Stderr).With().Timestamp().Str("service", publish.ServiceName).Logger()
			publishSvc = impl.NewPublish(&logger, cfg.Get())
			if publishSvc == nil {
				log.Fatalf(ctx, errors.New("failed to initialize publish service"), "please check the configuration")
			}

			// Register publish config hot-reload handler.
			if r, ok := publishSvc.(reloader); ok {
				cfg.OnReload(func(newCfg *config.Service) { r.Reload(newCfg) })
			}
		}
		{
			logger := zerolog.New(os.Stderr).With().Timestamp().Str("service", tidbcloud.ServiceName).Logger()
			// Tag metadata lives in the hotfix service, in this process: the
			// integration must not call itself over HTTP.
			resolveTagMetadata := func(ctx context.Context, repo, tag string) (*impl.TagMetadata, error) {
				res, err := hotfixSvc.QueryTagOfTidbx(ctx, &hotfix.QueryTagOfTidbxPayload{Repo: repo, Tag: tag})
				if err != nil {
					return nil, err
				}
				md := &impl.TagMetadata{}
				if res.Author != nil {
					md.Author = *res.Author
				}
				if res.Meta != nil && res.Meta.OpsReq != nil {
					opsReq := res.Meta.OpsReq
					md.ReleaseID = stringValue(opsReq.ReleaseID)
					md.ChangeID = stringValue(opsReq.ChangeID)
					md.StepKey = stringValue(opsReq.StepKey)
					md.ExecutionID = stringValue(opsReq.ExecutionID)
				}
				return md, nil
			}
			tidbcloudSvc = impl.NewTidbcloud(&logger, cfg.Get(), resolveTagMetadata)

			// Register tidbcloud config hot-reload handler.
			if r, ok := tidbcloudSvc.(reloader); ok {
				cfg.OnReload(func(newCfg *config.Service) { r.Reload(newCfg) })
			}
		}
	}

	// Wrap the services in endpoints that can be invoked from other services
	// potentially running in different processes.
	var (
		artifactEndpoints  *artifact.Endpoints
		devbuildEndpoints  *devbuild.Endpoints
		hotfixEndpoints    *hotfix.Endpoints
		publishEndpoints   *publish.Endpoints
		tidbcloudEndpoints *tidbcloud.Endpoints
	)
	{
		artifactEndpoints = artifact.NewEndpoints(artifactSvc)
		artifactEndpoints.Use(debug.LogPayloads())
		artifactEndpoints.Use(log.Endpoint)
		devbuildEndpoints = devbuild.NewEndpoints(devbuildSvc)
		devbuildEndpoints.Use(debug.LogPayloads())
		devbuildEndpoints.Use(log.Endpoint)
		hotfixEndpoints = hotfix.NewEndpoints(hotfixSvc)
		hotfixEndpoints.Use(debug.LogPayloads())
		hotfixEndpoints.Use(log.Endpoint)
		publishEndpoints = publish.NewEndpoints(publishSvc)
		publishEndpoints.Use(debug.LogPayloads())
		publishEndpoints.Use(log.Endpoint)
		tidbcloudEndpoints = tidbcloud.NewEndpoints(tidbcloudSvc)
		tidbcloudEndpoints.Use(debug.LogPayloads())
		tidbcloudEndpoints.Use(log.Endpoint)
	}

	// Create channel used by both the signal handler and server goroutines
	// to notify the main goroutine when to stop the server.
	errc := make(chan error)

	// Setup interrupt handler. This optional step configures the process so
	// that SIGINT and SIGTERM signals cause the services to stop gracefully.
	go func() {
		c := make(chan os.Signal, 1)
		signal.Notify(c, syscall.SIGINT, syscall.SIGTERM, syscall.SIGHUP)
		sig := <-c
		if sig == syscall.SIGHUP {
			log.Printf(ctx, "received SIGHUP, reloading configuration")
			if res := cfg.Reload(); res.Result != config.ReloadSuccess && res.Result != config.ReloadUnchanged {
				log.Printf(ctx, "config reload on SIGHUP failed: %v", res.Err)
			} else {
				log.Printf(ctx, "configuration reloaded successfully")
			}
			// Continue listening for SIGINT/SIGTERM.
			errc <- fmt.Errorf("%s", <-c)
		} else {
			errc <- fmt.Errorf("%s", sig)
		}
	}()

	var wg sync.WaitGroup
	ctx, cancel := context.WithCancel(ctx)

	// Start the config watcher: poll the mounted file and apply validated
	// revisions without a restart.
	go cfg.Start(ctx)

	// Serve the watcher metrics on a private listener. The business mux stays
	// public, so /metrics is never routed through the ingress.
	if *metricsAddr != "" {
		metricsServer := &http.Server{
			Addr:              *metricsAddr,
			Handler:           promhttp.HandlerFor(metricsRegistry, promhttp.HandlerOpts{}),
			ReadHeaderTimeout: 5 * time.Second,
		}
		go func() {
			log.Printf(ctx, "metrics server listening on %q", *metricsAddr)
			if err := metricsServer.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
				log.Printf(ctx, "metrics server failed: %v", err)
			}
		}()
		defer func() {
			shutdownCtx, shutdownCancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer shutdownCancel()
			_ = metricsServer.Shutdown(shutdownCtx)
		}()
	}

	// Start the servers and send errors (if any) to the error channel.
	switch *hostF {
	case "development":
		{
			addr := "http://localhost:8080"
			u, err := url.Parse(addr)
			if err != nil {
				log.Fatalf(ctx, err, "invalid URL %#v\n", addr)
			}
			if *secureF {
				u.Scheme = "https"
			}
			if *domainF != "" {
				u.Host = *domainF
			}
			if *httpPortF != "" {
				h, _, err := net.SplitHostPort(u.Host)
				if err != nil {
					log.Fatalf(ctx, err, "invalid URL %#v\n", u.Host)
				}
				u.Host = net.JoinHostPort(h, *httpPortF)
			} else if u.Port() == "" {
				u.Host = net.JoinHostPort(u.Host, "80")
			}
			handleHTTPServer(ctx, u, artifactEndpoints, devbuildEndpoints, hotfixEndpoints, publishEndpoints, tidbcloudEndpoints, cfg.Get().IdentityHeaders, cfg.Get().Identity, func() config.Authorization { return cfg.Get().Authorization }, int(browserCreatePort), &wg, errc, *dbgF)
		}

	case "product":
		{
			addr := "http://0.0.0.0:8080"
			u, err := url.Parse(addr)
			if err != nil {
				log.Fatalf(ctx, err, "invalid URL %#v\n", addr)
			}
			if *secureF {
				u.Scheme = "https"
			}
			if *domainF != "" {
				u.Host = *domainF
			}
			if *httpPortF != "" {
				h, _, err := net.SplitHostPort(u.Host)
				if err != nil {
					log.Fatalf(ctx, err, "invalid URL %#v\n", u.Host)
				}
				u.Host = net.JoinHostPort(h, *httpPortF)
			} else if u.Port() == "" {
				u.Host = net.JoinHostPort(u.Host, "80")
			}
			handleHTTPServer(ctx, u, artifactEndpoints, devbuildEndpoints, hotfixEndpoints, publishEndpoints, tidbcloudEndpoints, cfg.Get().IdentityHeaders, cfg.Get().Identity, func() config.Authorization { return cfg.Get().Authorization }, int(browserCreatePort), &wg, errc, *dbgF)
		}

	default:
		log.Fatal(ctx, fmt.Errorf("invalid host argument: %q (valid hosts: development|product)", *hostF))
	}

	// Wait for signal.
	log.Printf(ctx, "exiting (%v)", <-errc)

	// Send cancellation signal to the goroutines.
	cancel()

	wg.Wait()
	log.Printf(ctx, "exited")
}

// stringValue dereferences an optional string from a generated payload, where
// every field arrives as a pointer.
func stringValue(s *string) string {
	if s == nil {
		return ""
	}
	return *s
}
