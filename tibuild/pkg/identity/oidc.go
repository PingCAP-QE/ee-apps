package identity

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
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
	if client != nil {
		ctx = oidc.ClientContext(ctx, client)
	}
	provider, err := oidc.NewProvider(ctx, issuer)
	if err != nil {
		return nil, fmt.Errorf("discover issuer %q: %w", issuer, err)
	}
	verifier := &OIDCVerifier{}
	for _, audience := range audiences {
		verifier.verifiers = append(verifier.verifiers, provider.Verifier(&oidc.Config{ClientID: audience}))
	}
	return verifier, nil
}

// NewBrowserOIDCVerifier accepts a human identity issued to the browser's OAuth client.
func NewBrowserOIDCVerifier(ctx context.Context, issuer, clientID string, client *http.Client) (*OIDCVerifier, error) {
	if issuer == "" || clientID == "" {
		return nil, fmt.Errorf("browser OIDC requires an issuer and OAuth client ID")
	}
	verifier, err := NewOIDCVerifier(ctx, issuer, []string{clientID}, client)
	if err != nil {
		return nil, err
	}
	verifier.requireVerifiedEmail = true
	return verifier, nil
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
			ID:    token.Subject,
			Email: email,
			Name:  strings.TrimSpace(claims.Name),
			// A Google service account's ID token carries its own address. The
			// distinction matters downstream: ownership rules that exist to stop
			// one colleague acting as another must not be applied to automation,
			// which is authorized by capability instead.
			Service: service,
		}, nil
	}
	return User{}, fmt.Errorf("%w: %v", ErrNotAuthenticated, lastErr)
}
