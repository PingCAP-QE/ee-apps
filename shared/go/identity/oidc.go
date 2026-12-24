package identity

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"slices"
	"strings"

	"github.com/coreos/go-oidc/v3/oidc"
)

// OIDCVerifier authenticates an ID token against the issuer's published keys.
//
// This is the token a caller already presents to the Gateway; verifying it again
// here is not redundancy for its own sake. The Gateway's decision is expressed as
// headers, and a pod that talks to the service directly can write those headers.
// A signature cannot be written, and the keys that check it are public, so this
// service can trust the result without holding anything shared with the Gateway.
type OIDCVerifier struct {
	verifiers            []*oidc.IDTokenVerifier
	requireVerifiedEmail bool
}

// NewOIDCVerifier performs issuer discovery and prepares one verifier per
// accepted audience. client may be nil.
func NewOIDCVerifier(ctx context.Context, issuer string, audiences []string, client *http.Client) (*OIDCVerifier, error) {
	if len(audiences) == 0 {
		return nil, fmt.Errorf("at least one audience is required")
	}
	provider, err := discoverOIDCProvider(ctx, issuer, client)
	if err != nil {
		return nil, err
	}
	return newOIDCVerifier(provider, audiences, false), nil
}

// NewOIDCCredentials shares discovery and the issuer's public-key cache while
// building separate verifiers for machine and browser credentials.
func NewOIDCCredentials(ctx context.Context, issuer string, audiences []string, browserClientID string, client *http.Client) (Credentials, error) {
	if issuer == "" {
		return Credentials{}, fmt.Errorf("OIDC issuer is required")
	}
	if len(audiences) == 0 && browserClientID == "" {
		return Credentials{}, fmt.Errorf("OIDC requires machine audiences or a browser client ID")
	}
	if browserClientID != "" && slices.Contains(audiences, browserClientID) {
		return Credentials{}, fmt.Errorf("browser client ID must be distinct from machine audiences")
	}
	provider, err := discoverOIDCProvider(ctx, issuer, client)
	if err != nil {
		return Credentials{}, err
	}
	credentials := Credentials{OIDCIssuer: issuer}
	if len(audiences) > 0 {
		credentials.OIDC = newOIDCVerifier(provider, audiences, false)
	}
	if browserClientID != "" {
		credentials.BrowserOIDC = newOIDCVerifier(provider, []string{browserClientID}, true)
	}
	return credentials, nil
}

func discoverOIDCProvider(ctx context.Context, issuer string, client *http.Client) (*oidc.Provider, error) {
	if client != nil {
		ctx = oidc.ClientContext(ctx, client)
	}
	provider, err := oidc.NewProvider(ctx, issuer)
	if err != nil {
		return nil, fmt.Errorf("discover issuer %q: %w", issuer, err)
	}
	return provider, nil
}

func newOIDCVerifier(provider *oidc.Provider, audiences []string, requireVerifiedEmail bool) *OIDCVerifier {
	verifier := &OIDCVerifier{requireVerifiedEmail: requireVerifiedEmail}
	for _, audience := range audiences {
		verifier.verifiers = append(verifier.verifiers, provider.Verifier(&oidc.Config{ClientID: audience}))
	}
	return verifier
}

func isServiceAccountEmail(email string) bool {
	return strings.HasSuffix(email, ".gserviceaccount.com")
}

func (v *OIDCVerifier) Verify(ctx context.Context, rawToken string) (User, error) {
	var lastErr error
	for _, verifier := range v.verifiers {
		token, err := verifier.Verify(ctx, rawToken)
		if err != nil {
			lastErr = err
			continue
		}
		var claims struct {
			Email         string          `json:"email"`
			Name          string          `json:"name"`
			HostedDomain  string          `json:"hd"`
			EmailVerified json.RawMessage `json:"email_verified"`
		}
		if err := token.Claims(&claims); err != nil {
			return User{}, fmt.Errorf("read claims: %w", err)
		}
		email := strings.ToLower(strings.TrimSpace(claims.Email))
		service := isServiceAccountEmail(email)
		if v.requireVerifiedEmail && (string(claims.EmailVerified) != "true" || email == "" || service) {
			return User{}, fmt.Errorf("%w: browser identity requires a verified user email", ErrNotAuthenticated)
		}
		return User{
			ID:           token.Subject,
			HostedDomain: claims.HostedDomain,
			Email:        email,
			Name:         strings.TrimSpace(claims.Name),
			// A Google service account's ID token carries its own address. The
			// distinction matters downstream: ownership rules that exist to stop
			// one colleague acting as another must not be applied to automation,
			// which is authorized by capability instead.
			Service: service,
		}, nil
	}
	return User{}, fmt.Errorf("%w: %v", ErrNotAuthenticated, lastErr)
}
