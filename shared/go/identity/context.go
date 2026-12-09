// Package identity verifies request credentials and exposes the resulting
// principal through the request context.
package identity

import "context"

// User is the person or workload associated with a request.
type User struct {
	ID      string
	Email   string
	Name    string
	Service bool
	Browser bool
}

type principalKey struct{}
type presentedKey struct{}
type browserTokenKey struct{}

// WithUser installs an identity established by trusted application code.
func WithUser(ctx context.Context, user User) context.Context {
	return context.WithValue(ctx, principalKey{}, user)
}

// FromContext returns the request principal when one has been established.
func FromContext(ctx context.Context) (User, bool) {
	user, ok := ctx.Value(principalKey{}).(User)
	return user, ok
}

// CredentialPresented distinguishes an unauthenticated request with explicit
// credentials from one eligible for a service's credential-free fallback.
func CredentialPresented(ctx context.Context) bool {
	presented, _ := ctx.Value(presentedKey{}).(bool)
	return presented
}

// BrowserIDTokenFromContext returns the verified browser token for delegated
// authorization. Treat the returned value as sensitive.
func BrowserIDTokenFromContext(ctx context.Context) string {
	token, _ := ctx.Value(browserTokenKey{}).(string)
	return token
}
