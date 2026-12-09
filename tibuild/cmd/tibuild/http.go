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

	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/devbuildauth"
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
	"github.com/rs/zerolog"
)

// handleHTTPServer starts configures and starts a HTTP server on the given
// URL. It shuts down the server if any error is received in the error channel.
func handleHTTPServer(ctx context.Context, u *url.URL, artifactEndpoints *artifact.Endpoints, devbuildEndpoints *devbuild.Endpoints, hotfixEndpoints *hotfix.Endpoints, publishEndpoints *publish.Endpoints, tidbcloudEndpoints *tidbcloud.Endpoints, identityHeaders config.IdentityHeaders, identityCfg config.Identity, authorization func() config.Authorization, browserCreate func() config.BrowserDevBuildCreate, wg *sync.WaitGroup, errc chan error, dbg bool) {

	// Provide the transport specific request decoder and response encoder.
	// The goa http package has built-in support for JSON, XML and gob.
	// Other encodings can be used by providing the corresponding functions,
	// see goa.design/implement/encoding.
	var (
		dec = goahttp.RequestDecoder
		enc = goahttp.ResponseEncoder
	)

	// Register middleware before mounting the Goa routes. Authorization reads
	// the principal established by CallerIdentity.
	mux := goahttp.NewMuxer()
	mux.Use(log.HTTP(ctx))
	if dbg {
		mux.Use(debug.HTTP())
	}

	callerIdentity, err := httpmiddleware.CallerIdentity(ctx, identityHeaders, identityCfg)
	if err != nil {
		log.Fatalf(ctx, err, "cannot configure caller authentication")
	}
	mux.Use(callerIdentity)

	browserCfg := browserCreate()
	checkPermission, authzdConn, err := devbuildauth.NewBrowserCreateCheck(browserCfg.AuthzAddress, browserCfg.AuthzHost)
	if err != nil {
		log.Printf(ctx, "browser DevBuild authorization could not be configured")
	}
	checkBrowserCreate := func(ctx context.Context) (bool, error) {
		if checkPermission == nil || !browserCreate().Enabled {
			return false, nil
		}
		return checkPermission(ctx)
	}
	authzLogger := zerolog.New(os.Stderr).With().Timestamp().Str("component", "authz").Logger()
	mux.Use(httpmiddleware.Authorization(func() authz.Policy {
		current := authorization()
		return authz.Policy{
			Mode:            authz.Mode(current.Mode),
			AllowPrincipals: current.AllowPrincipals,
			Logger:          &authzLogger,
		}
	}, checkBrowserCreate))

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
	listBuilds := devbuildServer.List
	devbuildServer.List = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Query().Get("scope") == "mine" {
			w.Header().Set("Cache-Control", "private, no-store")
		}
		listBuilds.ServeHTTP(w, r)
	})
	capabilities := devbuildServer.Capabilities
	devbuildServer.Capabilities = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "private, no-store")
		capabilities.ServeHTTP(w, r)
	})
	artifactsvr.Mount(mux, artifactServer)
	devbuildsvr.Mount(mux, devbuildServer)
	hotfixsvr.Mount(mux, hotfixServer)
	publishsvr.Mount(mux, publishServer)
	tidbcloudsvr.Mount(mux, tidbcloudServer)

	// ** Mount health check handler **
	check := health.Handler(health.NewChecker())
	mux.Handle("GET", "/healthz", check)
	mux.Handle("GET", "/livez", check)
	if dir := os.Getenv("KO_DATA_PATH"); dir != "" {
		mountWeb(mux, os.DirFS(dir))
	}

	// Start HTTP server using default configuration, change the code to
	// configure the server as required by your service.
	srv := &http.Server{Addr: u.Host, Handler: mux, ReadHeaderTimeout: time.Second * 60}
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

	wg.Go(func() {
		if authzdConn != nil {
			defer authzdConn.Close()
		}
		// Start HTTP server in a separate goroutine.
		go func() {
			log.Printf(ctx, "HTTP server listening on %q", u.Host)
			errc <- srv.ListenAndServe()
		}()

		<-ctx.Done()
		log.Printf(ctx, "shutting down HTTP server at %q", u.Host)

		// Shutdown gracefully with a 30s timeout.
		ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
		defer cancel()

		err := srv.Shutdown(ctx)
		if err != nil {
			log.Printf(ctx, "failed to shutdown: %v", err)
		}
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
