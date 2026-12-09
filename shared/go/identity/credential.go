package identity

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"net/http"
	"strings"
)

// CredentialSource authenticates a bearer token and returns the principal it
// proves. Implementations must verify a signature or ask the issuer; parsing the
// token is not authentication.
type CredentialSource interface {
	Verify(ctx context.Context, rawToken string) (User, error)
}

// Credentials configures how signed tokens are authenticated.
type Credentials struct {
	// OIDC verifies tokens from one issuer.
	OIDC CredentialSource
	// OIDCIssuer routes a token to OIDC instead of ServiceAccount. It is the
	// "iss" claim the identity provider stamps; comparing it is not a trust
	// decision, only a choice of verifier.
	OIDCIssuer string
	// BrowserOIDC verifies browser tokens forwarded by a trusted gateway.
	BrowserOIDC CredentialSource
	// ServiceAccount verifies everything else with a TokenReview, which is what
	// tells a pod's token apart from a random string.
	ServiceAccount CredentialSource
}

// BrowserMode controls which credentials a service accepts for a request.
type BrowserMode uint8

const (
	// BrowserDisabled accepts bearer credentials only.
	BrowserDisabled BrowserMode = iota
	// BrowserAllowed accepts a forwarded browser token without Authorization.
	BrowserAllowed
	// BrowserRequired accepts a forwarded browser token and rejects mixed credentials.
	BrowserRequired
)

// HTTPOptions lets each service select its own forwarded header and requests.
type HTTPOptions struct {
	BrowserTokenHeader string
	BrowserMode        func(*http.Request) BrowserMode
}

// Middleware attaches verified identities. The next handler decides how to
// handle missing or rejected credentials, including whether to allow a fallback.
func Middleware(credentials Credentials, options HTTPOptions) func(http.Handler) http.Handler {
	return func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			mode := BrowserDisabled
			if options.BrowserMode != nil {
				mode = options.BrowserMode(r)
			}

			bearerHeader := r.Header.Get("Authorization")
			browserToken := r.Header.Get(options.BrowserTokenHeader)
			r.Header.Del(options.BrowserTokenHeader)

			ctx := r.Context()
			if bearerHeader != "" || browserToken != "" {
				ctx = context.WithValue(ctx, presentedKey{}, true)
			}
			user, ok := principalFromCredential(ctx, bearerHeader, browserToken, mode, credentials)
			if ok {
				ctx = WithUser(ctx, user)
				if user.Browser {
					ctx = context.WithValue(ctx, browserTokenKey{}, browserToken)
				}
			}
			next.ServeHTTP(w, r.WithContext(ctx))
		})
	}
}

func principalFromCredential(ctx context.Context, authorization, browserToken string, mode BrowserMode, credentials Credentials) (User, bool) {
	if authorization == "" {
		if mode == BrowserAllowed || mode == BrowserRequired {
			return browserPrincipal(ctx, browserToken, credentials.BrowserOIDC)
		}
		return User{}, false
	}
	if mode == BrowserRequired {
		return User{}, false
	}
	raw, ok := bearerToken(authorization)
	if !ok {
		return User{}, false
	}
	source := credentials.ServiceAccount
	if credentials.OIDC != nil && credentials.OIDCIssuer != "" {
		if issuer, ok := unverifiedIssuer(raw); ok && strings.EqualFold(issuer, credentials.OIDCIssuer) {
			source = credentials.OIDC
		}
	}
	if source == nil {
		return User{}, false
	}
	user, err := source.Verify(ctx, raw)
	if err != nil {
		return User{}, false
	}
	return user, true
}

func browserPrincipal(ctx context.Context, token string, source CredentialSource) (User, bool) {
	if source == nil || token == "" {
		return User{}, false
	}
	user, err := source.Verify(ctx, token)
	if err != nil || user.Service || user.Email == "" {
		return User{}, false
	}
	user.Browser = true
	return user, true
}

func bearerToken(header string) (string, bool) {
	const prefix = "bearer "
	if len(header) <= len(prefix) || !strings.EqualFold(header[:len(prefix)], prefix) {
		return "", false
	}
	token := strings.TrimSpace(header[len(prefix):])
	if token == "" {
		return "", false
	}
	return token, true
}

// unverifiedIssuer reads the "iss" claim of a JWT without verifying it. It is
// used only to choose which verifier runs, never to decide anything.
func unverifiedIssuer(rawToken string) (string, bool) {
	parts := strings.Split(rawToken, ".")
	if len(parts) != 3 {
		return "", false
	}
	payload, err := base64.RawURLEncoding.DecodeString(parts[1])
	if err != nil {
		return "", false
	}
	var claims struct {
		Issuer string `json:"iss"`
	}
	if err := json.Unmarshal(payload, &claims); err != nil {
		return "", false
	}
	if claims.Issuer == "" {
		return "", false
	}
	return claims.Issuer, true
}

// ErrNotAuthenticated means the token was well formed but did not authenticate.
var ErrNotAuthenticated = errors.New("token did not authenticate")
