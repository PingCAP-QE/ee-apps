package identity

import (
	"context"
	"fmt"
	"slices"
	"strings"

	authv1 "k8s.io/api/authentication/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

// ServiceAccountVerifier authenticates a pod's token with the Kubernetes
// TokenReview API.
//
// The API server is the only authority on whether a token is a valid, unexpired
// service account token for this cluster, so the service asks it instead of
// parsing claims. The principal it produces names the namespace and service
// account exactly, which is what a mutation allowlist can name.
type ServiceAccountVerifier struct {
	client    TokenReviewer
	audiences []string
}

// TokenReviewer is implemented by a Kubernetes TokenReview client.
type TokenReviewer interface {
	Create(context.Context, *authv1.TokenReview, metav1.CreateOptions) (*authv1.TokenReview, error)
}

// NewServiceAccountVerifier returns a verifier. An empty audience list asks the
// API server to accept the token's own audiences, which is what a token minted
// without a bound audience needs; a bound token must be requested with the
// audience it was minted for.
func NewServiceAccountVerifier(client TokenReviewer, audiences []string) *ServiceAccountVerifier {
	return &ServiceAccountVerifier{client: client, audiences: slices.Clone(audiences)}
}

func (v *ServiceAccountVerifier) Verify(ctx context.Context, rawToken string) (User, error) {
	review := &authv1.TokenReview{
		Spec: authv1.TokenReviewSpec{Token: rawToken, Audiences: v.audiences},
	}
	response, err := v.client.Create(ctx, review, metav1.CreateOptions{})
	if err != nil {
		return User{}, fmt.Errorf("token review: %w", err)
	}
	if !response.Status.Authenticated {
		return User{}, ErrNotAuthenticated
	}
	if len(v.audiences) > 0 && !hasAnyAudience(response.Status.Audiences, v.audiences) {
		// Any one of the configured audiences is enough. That lets an operator
		// accept a purpose-bound audience and the apiserver's own audience at
		// the same time while callers migrate, instead of alternating between
		// two values and breaking one set of callers each time.
		return User{}, fmt.Errorf("%w: token is not valid for any of the audiences %v", ErrNotAuthenticated, v.audiences)
	}
	namespace, serviceAccount, ok := parseServiceAccount(response.Status.User.Username)
	if !ok {
		return User{}, fmt.Errorf("%w: %q is not a service account", ErrNotAuthenticated, response.Status.User.Username)
	}
	return User{
		ID:      response.Status.User.Username,
		Email:   "serviceaccount:" + namespace + ":" + serviceAccount,
		Name:    namespace + "/" + serviceAccount,
		Service: true,
	}, nil
}

// parseServiceAccount accepts exactly "system:serviceaccount:<namespace>:<name>".
// Anything else - a node, a user, an aggregated API - is not a pod and must not
// inherit a pod's allowlist entry.
func parseServiceAccount(username string) (string, string, bool) {
	const prefix = "system:serviceaccount:"
	if !strings.HasPrefix(username, prefix) {
		return "", "", false
	}
	rest := strings.TrimPrefix(username, prefix)
	namespace, name, ok := strings.Cut(rest, ":")
	if !ok || namespace == "" || name == "" || strings.Contains(name, ":") {
		return "", "", false
	}
	return namespace, name, true
}

// hasAnyAudience reports whether the token is valid for at least one of the
// configured audiences.
func hasAnyAudience(got, want []string) bool {
	for _, audience := range got {
		for _, configured := range want {
			if audience == configured {
				return true
			}
		}
	}
	return false
}
