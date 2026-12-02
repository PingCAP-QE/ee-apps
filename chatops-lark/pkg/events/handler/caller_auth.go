package handler

import (
	"context"
	"os"

	"github.com/rs/zerolog/log"

	"github.com/PingCAP-QE/ee-apps/chatops-lark/pkg/token"
)

// ctxKeyServiceAccountToken is where a command's context carries this pod's
// token source. It is set once during context setup, next to the API URLs.
const ctxKeyServiceAccountToken = "serviceaccount.token"

// tokenPathFromEnv lets a deployment point at a projected token with a bound
// audience instead of the default kubelet mount. Empty means the standard path.
func tokenPathFromEnv() string {
	return os.Getenv("SERVICE_ACCOUNT_TOKEN_FILE")
}

// withServiceAccountToken stores this pod's token source in the context, so that
// commands calling TiBuild can authenticate themselves. TiBuild verifies the
// token with a TokenReview, so this service holds nothing shared with it.
func withServiceAccountToken(ctx context.Context) context.Context {
	return context.WithValue(ctx, ctxKeyServiceAccountToken, token.NewSource(tokenPathFromEnv()))
}

// serviceAccountAuthorization returns the Authorization header value for an
// outbound call.
//
// When the token is unavailable - a local run, a unit test - it returns false
// and the caller proceeds without a credential. The receiving service then sees
// no principal, which shows up in its logs; it is not silently trusted, because
// an absent credential proves nothing.
func serviceAccountAuthorization(ctx context.Context) (string, bool) {
	source, ok := ctx.Value(ctxKeyServiceAccountToken).(*token.Source)
	if !ok || source == nil {
		source = token.NewSource(tokenPathFromEnv())
	}
	header, err := source.Bearer()
	if err != nil {
		log.Warn().Err(err).Msg("no service account token; calling without authentication")
		return "", false
	}
	return header, true
}
