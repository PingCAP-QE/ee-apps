package main

import (
	"context"
	"fmt"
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
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/impl"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/authz"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/config"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/identity"
	"github.com/rs/zerolog"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/rest"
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

	// Build the service HTTP request multiplexer and mount debug and profiler
	// endpoints in debug mode.
	var mux goahttp.Muxer
	{
		mux = goahttp.NewMuxer()
		if dbg {
			// Mount pprof handlers for memory profiling under /debug/pprof.
			debug.MountPprofHandlers(debug.Adapt(mux))
			// Mount /debug endpoint to enable or disable debug logs at runtime.
			debug.MountDebugLogEnabler(debug.Adapt(mux))
		}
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
	browserCfg := browserCreate()
	checkPermission, authzdConn, err := authz.NewBrowserCreateCheck(browserCfg.AuthzAddress, browserCfg.AuthzHost)
	if err != nil {
		// A configuration error closes the browser create path while reads and
		// existing machine clients remain available.
		log.Printf(ctx, "browser DevBuild authorization could not be configured")
	}
	checkBrowserCreate := func(ctx context.Context) (bool, error) {
		if checkPermission == nil || !browserCreate().Enabled {
			return false, nil
		}
		return checkPermission(ctx)
	}
	devbuildServer.Capabilities = browserBuildCapabilities(devbuildServer.Capabilities, checkBrowserCreate)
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

	var handler http.Handler = mux

	// Authorization runs inside identity so that it sees the principal the
	// middleware resolved. TiBuild verifies caller credentials independently
	// of the Gateway's routing policy.
	authzLogger := zerolog.New(os.Stderr).With().Timestamp().Str("component", "authz").Logger()
	handler = authz.LiveMiddleware(func() authz.Policy {
		// Read on every request: mode and allow_principals are the values an
		// operator changes while watching the log, and the configuration is
		// hot-reloaded. A captured copy would keep the old list until a restart.
		current := authorization()
		return authz.Policy{
			Mode:               authz.Mode(current.Mode),
			AllowPrincipals:    current.AllowPrincipals,
			CheckBrowserCreate: checkBrowserCreate,
			Logger:             &authzLogger,
		}
	}, handler)
	identityHandler, err := callerIdentity(ctx, identityHeaders, identityCfg)
	if err != nil {
		log.Fatalf(ctx, err, "cannot configure caller authentication")
	}
	handler = identityHandler(handler)
	if dbg {
		// Log query and response bodies if debug logs are enabled.
		handler = debug.HTTP()(handler)
	}
	handler = log.HTTP(ctx)(handler)

	// Start HTTP server using default configuration, change the code to
	// configure the server as required by your service.
	srv := &http.Server{Addr: u.Host, Handler: handler, ReadHeaderTimeout: time.Second * 60}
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

// browserBuildCapabilities uses the create decision for the UI without
// requiring create access to read the product capabilities.
func browserBuildCapabilities(next http.Handler, check authz.BrowserCreateCheck) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "private, no-store")
		if user, ok := identity.FromContext(r.Context()); ok && user.Browser {
			allowed, err := check(r.Context())
			if err == nil && allowed {
				r = r.WithContext(authz.WithBrowserCreatePermission(r.Context()))
			}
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

// callerIdentity builds the middleware that resolves a principal.
//
// With credentials configured it verifies a bearer token first: a token from the
// configured OIDC issuer is checked against that issuer's public keys, anything
// else is offered to TokenReview, which is what tells a pod's service account
// token apart from a string someone typed. Headers are only consulted when an
// operator set TrustHeaders, and the service identity remains the last resort so
// automation keeps working while credentials are being rolled out.
func callerIdentity(ctx context.Context, headers config.IdentityHeaders, cfg config.Identity) (func(http.Handler) http.Handler, error) {
	headerNames := identity.Headers{
		UserID:    headers.UserID,
		UserEmail: headers.UserEmail,
		UserName:  headers.UserName,
	}
	policy := identity.Policy{
		TrustHeaders:    cfg.TrustedHeaders,
		ServiceIdentity: cfg.ServiceIdentity,
		ServiceName:     cfg.ServiceName,
	}

	var credentials identity.Credentials
	if oidc := cfg.Credentials.OIDC; oidc.Issuer != "" || oidc.BrowserClientID != "" {
		var err error
		credentials, err = identity.NewOIDCCredentials(ctx, oidc.Issuer, oidc.Audiences, oidc.BrowserClientID, nil)
		if err != nil {
			return nil, fmt.Errorf("configure OIDC credential verification: %w", err)
		}
	}
	if cfg.Credentials.ServiceAccount.Enabled {
		restConfig, err := rest.InClusterConfig()
		if err != nil {
			return nil, fmt.Errorf("token review requires in-cluster configuration: %w", err)
		}
		client, err := kubernetes.NewForConfig(restConfig)
		if err != nil {
			return nil, fmt.Errorf("build kubernetes client for token review: %w", err)
		}
		credentials.ServiceAccount = identity.NewServiceAccountVerifier(client, cfg.Credentials.ServiceAccount.Audiences)
	}

	return identity.NewCredentialMiddleware(headerNames, policy, credentials), nil
}
