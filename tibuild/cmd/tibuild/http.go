package main

import (
	"context"
	"net/http"
	"net/url"
	"os"
	"sync"
	"time"

	"goa.design/clue/debug"
	"goa.design/clue/health"
	"goa.design/clue/log"
	goahttp "goa.design/goa/v3/http"

	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/account"
	artifact "github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/artifact"
	devbuild "github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/devbuild"
	hotfix "github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/hotfix"
	accountsvr "github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/http/account/server"
	artifactsvr "github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/http/artifact/server"
	devbuildsvr "github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/http/devbuild/server"
	hotfixsvr "github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/http/hotfix/server"
	publishsvr "github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/http/publish/server"
	tidbcloudsvr "github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/http/tidbcloud/server"
	publish "github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/publish"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/tidbcloud"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/httpmiddleware"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/impl"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/authz"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/config"
	tibuildidentity "github.com/PingCAP-QE/ee-apps/tibuild/pkg/identity"
	"github.com/rs/zerolog"
)

// handleHTTPServer mounts the API and health routes on the service listener.
func handleHTTPServer(ctx context.Context, u *url.URL, gatewayBuildAddr string, artifactEndpoints *artifact.Endpoints, devbuildEndpoints *devbuild.Endpoints, hotfixEndpoints *hotfix.Endpoints, publishEndpoints *publish.Endpoints, tidbcloudEndpoints *tidbcloud.Endpoints, identityHeaders config.IdentityHeaders, identityCfg config.Identity, authorization func() config.Authorization, wg *sync.WaitGroup, errc chan error, dbg bool) {

	// Provide the transport specific request decoder and response encoder.
	// The goa http package has built-in support for JSON, XML and gob.
	// Other encodings can be used by providing the corresponding functions,
	// see goa.design/implement/encoding.
	var (
		dec = goahttp.RequestDecoder
		enc = goahttp.ResponseEncoder
	)

	// Register middleware before mounting the Goa routes. Authorization reads
	// the principal established by the identity middleware.
	mux := goahttp.NewMuxer()
	mux.Use(log.HTTP(ctx))
	if dbg {
		mux.Use(debug.HTTP())
	}

	callerIdentity, err := httpmiddleware.NewCallerIdentity(ctx, identityHeaders, identityCfg)
	if err != nil {
		log.Fatalf(ctx, err, "cannot configure caller authentication")
	}
	mux.Use(callerIdentity)

	authzLogger := zerolog.New(os.Stderr).With().Timestamp().Str("component", "authz").Logger()
	mux.Use(httpmiddleware.AuthorizeCaller(func() authz.Policy {
		current := authorization()
		return authz.Policy{
			Mode:            authz.Mode(current.Mode),
			AllowPrincipals: current.AllowPrincipals,
			ReadPrincipals:  current.ReadPrincipals,
			Logger:          &authzLogger,
		}
	}))

	if dbg {
		debug.MountPprofHandlers(debug.Adapt(mux))
		debug.MountDebugLogEnabler(debug.Adapt(mux))
	}

	// Wrap the endpoints with the transport specific layers. The generated
	// server packages contains code generated from the design which maps
	// the service input and output data structures to HTTP requests and
	// responses.
	var (
		artifactServer  *artifactsvr.Server
		devbuildServer  *devbuildsvr.Server
		hotfixServer    *hotfixsvr.Server
		publishServer   *publishsvr.Server
		tidbcloudServer *tidbcloudsvr.Server
	)
	{
		eh := errorHandler(ctx)
		artifactServer = artifactsvr.New(artifactEndpoints, mux, dec, enc, eh, nil)
		devbuildServer = devbuildsvr.New(devbuildEndpoints, mux, dec, enc, eh, nil)
		hotfixServer = hotfixsvr.New(hotfixEndpoints, mux, dec, enc, eh, nil)
		publishServer = publishsvr.New(publishEndpoints, mux, dec, enc, eh, nil)
		tidbcloudServer = tidbcloudsvr.New(tidbcloudEndpoints, mux, dec, enc, eh, nil)
	}

	// Configure the mux.
	accountsvr.Mount(mux, accountsvr.New(account.NewEndpoints(impl.Account{}), mux, dec, enc, errorHandler(ctx), nil))
	devbuildServer.List = noStorePersonalBuildList(devbuildServer.List)
	devbuildServer.ListByScenario = noStorePersonalBuildList(devbuildServer.ListByScenario)
	artifactsvr.Mount(mux, artifactServer)
	devbuildsvr.Mount(mux, devbuildServer)
	hotfixsvr.Mount(mux, hotfixServer)
	publishsvr.Mount(mux, publishServer)
	tidbcloudsvr.Mount(mux, tidbcloudServer)

	// ** Mount health check handler **
	check := health.Handler(health.NewChecker())
	mux.Handle("GET", "/healthz", check)
	mux.Handle("GET", "/livez", check)

	for _, m := range artifactServer.Mounts {
		log.Printf(ctx, "HTTP %q mounted on %s %s", m.Method, m.Verb, m.Pattern)
	}
	for _, m := range devbuildServer.Mounts {
		log.Printf(ctx, "HTTP %q mounted on %s %s", m.Method, m.Verb, m.Pattern)
	}
	for _, m := range publishServer.Mounts {
		log.Printf(ctx, "HTTP %q mounted on %s %s", m.Method, m.Verb, m.Pattern)
	}
	for _, m := range tidbcloudServer.Mounts {
		log.Printf(ctx, "HTTP %q mounted on %s %s", m.Method, m.Verb, m.Pattern)
	}
	for _, m := range hotfixServer.Mounts {
		log.Printf(ctx, "HTTP %q mounted on %s %s", m.Method, m.Verb, m.Pattern)
	}

	serveHTTP(ctx, u.Host, mux, wg, errc)
	if gatewayBuildAddr != "" {
		serveHTTP(ctx, gatewayBuildAddr, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Cache-Control", "private, no-store")
			mux.ServeHTTP(w, r.WithContext(tibuildidentity.WithGatewayBuildListener(r.Context())))
		}), wg, errc)
	}
}

func serveHTTP(ctx context.Context, addr string, handler http.Handler, wg *sync.WaitGroup, errc chan error) {
	srv := &http.Server{Addr: addr, Handler: handler, ReadHeaderTimeout: time.Second * 60}
	wg.Go(func() {
		// Start HTTP server in a separate goroutine.
		go func() {
			log.Printf(ctx, "HTTP server listening on %q", addr)
			if err := srv.ListenAndServe(); err != nil && err != http.ErrServerClosed {
				select {
				case errc <- err:
				case <-ctx.Done():
				}
			}
		}()

		<-ctx.Done()
		log.Printf(ctx, "shutting down HTTP server at %q", addr)

		// Shutdown gracefully with a 30s timeout.
		ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
		defer cancel()

		err := srv.Shutdown(ctx)
		if err != nil {
			log.Printf(ctx, "failed to shutdown: %v", err)
		}
	})
}

func noStorePersonalBuildList(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Query().Get("scope") == "mine" {
			w.Header().Set("Cache-Control", "private, no-store")
		}
		next.ServeHTTP(w, r)
	})
}

// errorHandler returns a function that writes and logs the given error.
// The function also writes and logs the error unique ID so that it's possible
// to correlate.
func errorHandler(logCtx context.Context) func(context.Context, http.ResponseWriter, error) {
	return func(ctx context.Context, w http.ResponseWriter, err error) {
		log.Printf(logCtx, "ERROR: %s", err.Error())
	}
}
