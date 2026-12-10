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

const browserIDTokenHeader = "X-Tibuild-Id-Token"

// CallerIdentity provides the identity middleware for each HTTP listener.
type CallerIdentity struct {
	API           func(http.Handler) http.Handler
	BrowserCreate func(http.Handler) http.Handler
}

// NewCallerIdentity configures the shared verifiers and the TiBuild fallback.
func NewCallerIdentity(ctx context.Context, headers config.IdentityHeaders, cfg config.Identity) (CallerIdentity, error) {
	var credentials identity.Credentials
	if oidc := cfg.Credentials.OIDC; oidc.Issuer != "" || oidc.BrowserClientID != "" {
		var err error
		credentials, err = identity.NewOIDCCredentials(ctx, oidc.Issuer, oidc.Audiences, oidc.BrowserClientID, nil)
		if err != nil {
			return CallerIdentity{}, fmt.Errorf("configure OIDC credential verification: %w", err)
		}
	}
	if cfg.Credentials.ServiceAccount.Enabled {
		restConfig, err := rest.InClusterConfig()
		if err != nil {
			return CallerIdentity{}, fmt.Errorf("token review requires in-cluster configuration: %w", err)
		}
		client, err := kubernetes.NewForConfig(restConfig)
		if err != nil {
			return CallerIdentity{}, fmt.Errorf("build kubernetes client for token review: %w", err)
		}
		credentials.ServiceAccount = identity.NewServiceAccountVerifier(client.AuthenticationV1().TokenReviews(), cfg.Credentials.ServiceAccount.Audiences)
	}
	return newCallerIdentity(headers, cfg, credentials), nil
}

func newCallerIdentity(headers config.IdentityHeaders, cfg config.Identity, credentials identity.Credentials) CallerIdentity {
	fallback := tibuildidentity.NewFallbackMiddleware(tibuildidentity.Headers{
		UserID: headers.UserID, UserEmail: headers.UserEmail, UserName: headers.UserName,
	}, tibuildidentity.Policy{
		TrustHeaders: cfg.TrustedHeaders, ServiceIdentity: cfg.ServiceIdentity, ServiceName: cfg.ServiceName,
	})
	apiIdentity := identity.Middleware(credentials, identity.HTTPOptions{
		BrowserTokenHeader: browserIDTokenHeader,
		BrowserMode: func(r *http.Request) identity.BrowserMode {
			if r.Method == http.MethodGet {
				return identity.BrowserAllowed
			}
			return identity.BrowserDisabled
		},
	})
	return CallerIdentity{
		API: func(next http.Handler) http.Handler {
			return apiIdentity(fallback(next))
		},
		BrowserCreate: identity.Middleware(credentials, identity.HTTPOptions{
			BrowserTokenHeader: browserIDTokenHeader,
			BrowserMode:        func(*http.Request) identity.BrowserMode { return identity.BrowserRequired },
		}),
	}
}
