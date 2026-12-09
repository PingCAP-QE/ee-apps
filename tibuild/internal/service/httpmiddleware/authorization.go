package httpmiddleware

import (
	"encoding/json"
	"net/http"

	"github.com/PingCAP-QE/ee-apps/shared/go/identity"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/devbuildauth"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/authz"
)

// Authorization applies the service policy and delegates browser writes to authzd.
func Authorization(policy func() authz.Policy, check devbuildauth.BrowserCreateCheck) func(http.Handler) http.Handler {
	return func(next http.Handler) http.Handler {
		servicePolicy := authz.LiveMiddleware(policy, next)
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			user, ok := identity.FromContext(r.Context())
			if !ok || !user.Browser || authz.ActionForMethod(r.Method) == authz.ActionRead {
				servicePolicy.ServeHTTP(w, r)
				return
			}
			if r.Pattern != devbuildCreatePattern || check == nil {
				writeAuthorizationError(w, http.StatusForbidden, "Browser mutation is not authorized.")
				return
			}
			allowed, err := check(r.Context())
			if err != nil {
				writeAuthorizationError(w, http.StatusServiceUnavailable, "Build creation authorization is unavailable.")
				return
			}
			if !allowed {
				writeAuthorizationError(w, http.StatusForbidden, "You do not have permission to create a development build.")
				return
			}
			ctx := devbuildauth.WithBrowserCreatePermission(r.Context())
			next.ServeHTTP(w, r.WithContext(ctx))
		})
	}
}

func writeAuthorizationError(w http.ResponseWriter, status int, message string) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(struct {
		Code    int    `json:"code"`
		Message string `json:"message"`
	}{Code: status, Message: message})
}
