package impl

import (
	"context"
	"net/http"

	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/account"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/identity"
)

// Account serves the current user's profile.
type Account struct{}

func (Account) Me(ctx context.Context) (*account.MeResult, error) {
	user, ok := identity.FromContext(ctx)
	if !ok || user.Service || user.Email == "" {
		return nil, &account.AccountUnauthorizedError{Code: http.StatusUnauthorized, Message: "authenticated user required"}
	}
	result := &account.MeResult{Email: user.Email, CacheControl: "private, no-store"}
	if user.Name != "" {
		result.Name = &user.Name
	}
	return result, nil
}
