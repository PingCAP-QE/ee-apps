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

// BrowserIDTokenHeader carries the ID token from the Gateway browser policy.
const BrowserIDTokenHeader = "X-Tibuild-Id-Token"

type browserTokenKey struct{}

// BrowserIDTokenFromContext returns the verified browser credential for an authzd check.
func BrowserIDTokenFromContext(ctx context.Context) string {
	token, _ := ctx.Value(browserTokenKey{}).(string)
	return token
}

// BrowserClientHeader selects the cookie-authenticated route. It carries no identity.
const BrowserClientHeader = "X-Tibuild-Client"

func isBrowserCreateRequest(r *http.Request) bool {
	return r.Method == http.MethodPost && r.URL.Path == "/api/v2/devbuilds" &&
		r.Header.Get(BrowserClientHeader) == "web"
}

// Credentials configures how signed tokens are authenticated.
type Credentials struct {
	// OIDC verifies tokens from one issuer.
	OIDC CredentialSource
	// OIDCIssuer routes a token to OIDC instead of ServiceAccount. It is the
	// "iss" claim the identity provider stamps; comparing it is not a trust
	// decision, only a choice of verifier.
	OIDCIssuer string
	// BrowserOIDC verifies the forwarded browser token for reads and browser DevBuild creation.
	BrowserOIDC CredentialSource
	// ServiceAccount verifies everything else with a TokenReview, which is what
	// tells a pod's token apart from a random string.
	ServiceAccount CredentialSource
}

// NewCredentialMiddleware resolves the principal of a request, preferring a
// verified credential over anything a caller can write.
//
// Order:
//  1. a bearer token verified by Credentials;
//  2. a forwarded browser ID token on reads without bearer credentials;
//  3. the identity headers, only when Policy.TrustHeaders is set;
//  4. Policy.ServiceIdentity.
//
// A request with none of them ends up with no principal, which authorization
// sees as hasPrincipal=false. That is the state a direct ClusterIP caller used to
// reach: nothing proved who it was.
// Browser create requests require a verified browser credential with no fallback.
func NewCredentialMiddleware(headers Headers, policy Policy, credentials Credentials) func(http.Handler) http.Handler {
	headers = withDefaultHeaders(headers)
	return func(next http.Handler) http.Handler {
		fallback := NewMiddleware(headers, policy)(next)
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			user, ok := principalFromCredential(r, credentials)
			// The forwarded ID token is only needed by the verifier.
			browserToken := r.Header.Get(BrowserIDTokenHeader)
			r.Header.Del(BrowserIDTokenHeader)
			if isBrowserCreateRequest(r) && !ok {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusUnauthorized)
				_, _ = w.Write([]byte(`{"code":401,"message":"Sign in to create a development build."}`))
				return
			}
			if ok {
				ctx := WithUser(r.Context(), user)
				if user.Browser {
					ctx = context.WithValue(ctx, browserTokenKey{}, browserToken)
				}
				next.ServeHTTP(w, r.WithContext(ctx))
				return
			}
			// Fall back to the header/service-identity behaviour. Kept for
			// deployments that have not configured credentials yet.
			fallback.ServeHTTP(w, r)
		})
	}
}

func principalFromCredential(r *http.Request, credentials Credentials) (User, bool) {
	if isBrowserCreateRequest(r) {
		if r.Header.Get("Authorization") != "" {
			return User{}, false
		}
		return browserPrincipal(r, credentials.BrowserOIDC)
	}
	raw, ok := bearerToken(r.Header.Get("Authorization"))
	if !ok {
		if r.Method != http.MethodGet {
			return User{}, false
		}
		return browserPrincipal(r, credentials.BrowserOIDC)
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
	user, err := source.Verify(r.Context(), raw)
	if err != nil {
		return User{}, false
	}
	return user, true
}

func browserPrincipal(r *http.Request, source CredentialSource) (User, bool) {
	token := r.Header.Get(BrowserIDTokenHeader)
	if source == nil || token == "" {
		return User{}, false
	}
	user, err := source.Verify(r.Context(), token)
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

func withDefaultHeaders(headers Headers) Headers {
	if headers.UserID == "" {
		headers.UserID = DefaultUserIDHeader
	}
	if headers.UserEmail == "" {
		headers.UserEmail = DefaultUserEmailHeader
	}
	if headers.UserName == "" {
		headers.UserName = DefaultUserNameHeader
	}
	return headers
}
