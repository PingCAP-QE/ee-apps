package httpmiddleware

import (
	"context"
	"fmt"
	"net/http"

	"github.com/PingCAP-QE/ee-apps/shared/go/identity"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/config"
	tibuildidentity "github.com/PingCAP-QE/ee-apps/tibuild/pkg/identity"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/rest"
)

const browserIDTokenHeader = "X-Authzd-Id-Token"

// NewCallerIdentity configures the shared verifiers and the TiBuild fallback.
func NewCallerIdentity(ctx context.Context, headers config.IdentityHeaders, cfg config.Identity, splitListeners bool) (func(http.Handler) http.Handler, error) {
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
	return newCallerIdentity(headers, cfg, splitListeners, credentials), nil
}

func newCallerIdentity(headers config.IdentityHeaders, cfg config.Identity, splitListeners bool, credentials identity.Credentials) func(http.Handler) http.Handler {
	fallback := tibuildidentity.NewFallbackMiddleware(tibuildidentity.Headers{
		UserID: headers.UserID, UserEmail: headers.UserEmail, UserName: headers.UserName,
	}, tibuildidentity.Policy{
		TrustHeaders: cfg.TrustedHeaders, ServiceIdentity: cfg.ServiceIdentity, ServiceName: cfg.ServiceName,
	})
	// Keep the two trust domains disjoint. A Google bearer must never
	// reach a build via the cluster listener, even for an allowlisted email.
	local := identity.Middleware(identity.Credentials{ServiceAccount: credentials.ServiceAccount}, identity.HTTPOptions{BrowserTokenHeader: browserIDTokenHeader})
	gatewayCredentials := credentials
	gatewayCredentials.ServiceAccount = nil
	gateway := identity.Middleware(gatewayCredentials, identity.HTTPOptions{
		BrowserTokenHeader: browserIDTokenHeader,
		BrowserMode:        func(*http.Request) identity.BrowserMode { return identity.BrowserAllowed },
	})
	standard := identity.Middleware(credentials, identity.HTTPOptions{
		BrowserTokenHeader: browserIDTokenHeader,
		BrowserMode: func(r *http.Request) identity.BrowserMode {
			if r.Method == http.MethodGet {
				return identity.BrowserAllowed
			}
			return identity.BrowserDisabled
		},
	})
	return func(next http.Handler) http.Handler {
		localHandler, gatewayHandler, standardHandler := local(next), gateway(next), standard(fallback(next))
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			switch {
			case tibuildidentity.FromGatewayBuildListener(r.Context()):
				gatewayHandler.ServeHTTP(w, r)
			case splitListeners || scenarioBuild(r) || legacyBuild(r):
				localHandler.ServeHTTP(w, r)
			default:
				standardHandler.ServeHTTP(w, r)
			}
		})
	}
}

// GatewayHandler marks requests at the listener boundary. The Gateway-only
// Service must be reachable exclusively by the authzd-protected data plane.
func GatewayHandler(mux http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "private, no-store")
		mux.ServeHTTP(w, r.WithContext(tibuildidentity.WithGatewayBuildListener(r.Context())))
	})
}
