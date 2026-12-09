package httpmiddleware

import (
	"context"
	"fmt"
	"net/http"

	"github.com/PingCAP-QE/ee-apps/shared/go/identity"
	devbuildsvr "github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/http/devbuild/server"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/config"
	tibuildidentity "github.com/PingCAP-QE/ee-apps/tibuild/pkg/identity"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/rest"
)

const browserIDTokenHeader = "X-Tibuild-Id-Token"

var devbuildCreatePattern = http.MethodPost + " " + devbuildsvr.CreateDevbuildPath()

// CallerIdentity configures the shared verifiers and the TiBuild fallback.
func CallerIdentity(ctx context.Context, headers config.IdentityHeaders, cfg config.Identity) (func(http.Handler) http.Handler, error) {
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
		credentials.ServiceAccount = identity.NewServiceAccountVerifier(client.AuthenticationV1().TokenReviews(), cfg.Credentials.ServiceAccount.Audiences)
	}
	return tibuildCallerMiddleware(headers, cfg, credentials), nil
}

func tibuildCallerMiddleware(headers config.IdentityHeaders, cfg config.Identity, credentials identity.Credentials) func(http.Handler) http.Handler {
	fallback := tibuildidentity.NewFallbackMiddleware(tibuildidentity.Headers{
		UserID: headers.UserID, UserEmail: headers.UserEmail, UserName: headers.UserName,
	}, tibuildidentity.Policy{
		TrustHeaders: cfg.TrustedHeaders, ServiceIdentity: cfg.ServiceIdentity, ServiceName: cfg.ServiceName,
	})
	authenticate := identity.Middleware(credentials, identity.HTTPOptions{
		BrowserTokenHeader: browserIDTokenHeader,
		BrowserMode:        tibuildBrowserMode,
	})
	return func(next http.Handler) http.Handler {
		local := fallback(next)
		return authenticate(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if tibuildBrowserMode(r) == identity.BrowserRequired {
				if user, ok := identity.FromContext(r.Context()); !ok || !user.Browser {
					writeAuthorizationError(w, http.StatusUnauthorized, "Sign in to create a development build.")
					return
				}
			}
			local.ServeHTTP(w, r)
		}))
	}
}

func tibuildBrowserMode(r *http.Request) identity.BrowserMode {
	if r.Pattern == devbuildCreatePattern && r.Header.Get("X-Tibuild-Client") == "web" {
		return identity.BrowserRequired
	}
	if r.Method == http.MethodGet {
		return identity.BrowserAllowed
	}
	return identity.BrowserDisabled
}
