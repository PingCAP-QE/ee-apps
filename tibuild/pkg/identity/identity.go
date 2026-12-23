// Package identity holds TiBuild's local identity fallback policy.
package identity

import (
	"context"
	"net/http"
	"strings"

	sharedidentity "github.com/PingCAP-QE/ee-apps/shared/go/identity"
)

const (
	DefaultUserIDHeader    = "X-User-Id"
	DefaultUserEmailHeader = "X-User-Email"
	DefaultUserNameHeader  = "X-User-Name"
)

// Policy configures TiBuild's identity fallback for requests without credentials.
type Policy struct {
	// TrustHeaders accepts the identity headers as a principal. Enable only
	// once the Gateway strips client values and injects verified claims.
	TrustHeaders bool
	// ServiceIdentity is the principal used for requests that carry no
	// trusted user. Empty means "no principal at all".
	ServiceIdentity string
	// ServiceName is the display name of ServiceIdentity.
	ServiceName string
}

// Headers configures the names of identity headers asserted by the trusted
// ingress. Empty values use the standard X-User-* names.
type Headers struct {
	UserID    string
	UserEmail string
	UserName  string
}

type assertedKey struct{}

type gatewayBuildListenerKey struct{}

// WithGatewayBuildListener labels requests accepted by the listener reserved
// for Gateway traffic authorized by authzd. No request header sets this flag.
func WithGatewayBuildListener(ctx context.Context) context.Context {
	return context.WithValue(ctx, gatewayBuildListenerKey{}, true)
}

func FromGatewayBuildListener(ctx context.Context) bool {
	return ctx.Value(gatewayBuildListenerKey{}) == true
}

// WithAsserted records the raw identity headers of a request without promoting
// them to a principal. It exists so that logs and audit trails can show what a
// caller claimed, even when that claim is not trusted.
func WithAsserted(ctx context.Context, user sharedidentity.User) context.Context {
	return context.WithValue(ctx, assertedKey{}, user)
}

// AssertedFromContext returns the identity headers as sent by the caller. Never
// use it for an authorization decision: it is attacker-controlled unless
// Policy.TrustHeaders is set, and even then only the Gateway may have written
// it.
func AssertedFromContext(ctx context.Context) (sharedidentity.User, bool) {
	user, ok := ctx.Value(assertedKey{}).(sharedidentity.User)
	return user, ok
}

// NewFallbackMiddleware applies the service's explicit legacy identity settings
// when the shared middleware did not receive credentials.
//
// Resolution order:
//  1. the identity headers, but only when Policy.TrustHeaders is set;
//  2. otherwise Policy.ServiceIdentity, marked User.Service.
//
// A request with neither ends up with no principal, which callers see as
// FromContext returning false.
func NewFallbackMiddleware(headers Headers, policy Policy) func(http.Handler) http.Handler {
	if headers.UserID == "" {
		headers.UserID = DefaultUserIDHeader
	}
	if headers.UserEmail == "" {
		headers.UserEmail = DefaultUserEmailHeader
	}
	if headers.UserName == "" {
		headers.UserName = DefaultUserNameHeader
	}
	service := sharedidentity.User{
		Email:   strings.ToLower(strings.TrimSpace(policy.ServiceIdentity)),
		Name:    strings.TrimSpace(policy.ServiceName),
		Service: true,
	}
	return func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if _, ok := sharedidentity.FromContext(r.Context()); ok || sharedidentity.CredentialPresented(r.Context()) {
				next.ServeHTTP(w, r)
				return
			}
			asserted := sharedidentity.User{
				ID:    strings.TrimSpace(r.Header.Get(headers.UserID)),
				Email: strings.ToLower(strings.TrimSpace(r.Header.Get(headers.UserEmail))),
				Name:  strings.TrimSpace(r.Header.Get(headers.UserName)),
			}
			ctx := r.Context()
			if asserted.ID != "" || asserted.Email != "" || asserted.Name != "" {
				ctx = WithAsserted(ctx, asserted)
			}
			switch {
			case policy.TrustHeaders && (asserted.Email != "" || asserted.ID != ""):
				ctx = sharedidentity.WithUser(ctx, asserted)
			case service.Email != "":
				ctx = sharedidentity.WithUser(ctx, service)
			}
			next.ServeHTTP(w, r.WithContext(ctx))
		})
	}
}
