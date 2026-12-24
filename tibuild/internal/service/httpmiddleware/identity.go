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
func NewCallerIdentity(ctx context.Context, headers config.IdentityHeaders, cfg config.Identity) (func(http.Handler) http.Handler, error) {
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
	return newCallerIdentity(headers, cfg, credentials), nil
}

func newCallerIdentity(headers config.IdentityHeaders, cfg config.Identity, credentials identity.Credentials) func(http.Handler) http.Handler {
	fallback := tibuildidentity.NewFallbackMiddleware(tibuildidentity.Headers{
		UserID: headers.UserID, UserEmail: headers.UserEmail, UserName: headers.UserName,
	}, tibuildidentity.Policy{
		TrustHeaders: cfg.TrustedHeaders, ServiceIdentity: cfg.ServiceIdentity, ServiceName: cfg.ServiceName,
	})
	authenticate := identity.Middleware(credentials, identity.HTTPOptions{
		BrowserTokenHeader: browserIDTokenHeader,
		BrowserMode: func(r *http.Request) identity.BrowserMode {
			if r.Method == http.MethodGet || r.Method == http.MethodHead || browserDevbuildCreate(r) ||
				(tibuildidentity.FromGatewayBuildListener(r.Context()) && restrictedBrowserBuild(r)) {
				return identity.BrowserAllowed
			}
			return identity.BrowserDisabled
		},
	})
	return func(next http.Handler) http.Handler {
		return authenticate(fallback(next))
	}
}
