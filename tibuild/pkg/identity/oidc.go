package identity

import (
	"context"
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
	verifiers []*oidc.IDTokenVerifier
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
			Email string `json:"email"`
			Name  string `json:"name"`
		}
		if err := token.Claims(&claims); err != nil {
			return User{}, fmt.Errorf("read claims: %w", err)
		}
		email := strings.ToLower(strings.TrimSpace(claims.Email))
		return User{
			ID:    token.Subject,
			Email: email,
			Name:  strings.TrimSpace(claims.Name),
			// A Google service account's ID token carries its own address. The
			// distinction matters downstream: ownership rules that exist to stop
			// one colleague acting as another must not be applied to automation,
			// which is authorized by capability instead.
			Service: isServiceAccountEmail(email),
		}, nil
	}
	return User{}, fmt.Errorf("%w: %v", ErrNotAuthenticated, lastErr)
}
