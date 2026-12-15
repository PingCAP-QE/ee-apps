package authn

import (
	"context"

	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/authz"
)

type callerKey struct{}
type callerTokenKey struct{}

// WithCallerToken retains the verified bearer token for authenticated delegation.
// It is never serialized as an identity claim or included in logs.
func WithCallerToken(ctx context.Context, token string) context.Context {
	return context.WithValue(ctx, callerTokenKey{}, token)
}

func CallerTokenFromContext(ctx context.Context) string {
	token, _ := ctx.Value(callerTokenKey{}).(string)
	return token
}

// WithCaller stores an authenticated caller in the context.
func WithCaller(ctx context.Context, caller authz.Caller) context.Context {
	return context.WithValue(ctx, callerKey{}, caller)
}

// CallerFromContext returns the authenticated caller, if any.
func CallerFromContext(ctx context.Context) (authz.Caller, bool) {
	caller, ok := ctx.Value(callerKey{}).(authz.Caller)
	return caller, ok
}
