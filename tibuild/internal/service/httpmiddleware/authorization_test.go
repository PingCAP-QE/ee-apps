package httpmiddleware

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/PingCAP-QE/ee-apps/shared/go/identity"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/devbuildauth"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/authz"
	"github.com/stretchr/testify/require"
	goahttp "goa.design/goa/v3/http"
)

func TestAuthorizationChecksBrowserCreateOnlyOnTheWriteRoute(t *testing.T) {
	const create = "/api/v2/devbuilds"
	browser := identity.User{Email: "dev@example.com", Browser: true}
	service := identity.User{Email: "serviceaccount:chatops-lark:chatops-lark", Service: true}
	policy := func() authz.Policy {
		return authz.Policy{Mode: authz.ModeEnforce, AllowPrincipals: []string{service.Email}}
	}
	for _, tc := range []struct {
		name, method, path string
		user               identity.User
		grant, unavailable bool
		status, calls      int
	}{
		{"allowed create", http.MethodPost, create, browser, true, false, http.StatusNoContent, 1},
		{"denied create", http.MethodPost, create, browser, false, false, http.StatusForbidden, 1},
		{"unavailable authzd", http.MethodPost, create, browser, false, true, http.StatusServiceUnavailable, 1},
		{"browser rerun", http.MethodPost, "/api/v2/devbuilds/42/rerun", browser, true, false, http.StatusForbidden, 0},
		{"form options", http.MethodGet, create + "/capabilities", browser, true, true, http.StatusNoContent, 0},
		{"header-only human", http.MethodPost, create, identity.User{Email: browser.Email}, true, false, http.StatusForbidden, 0},
		{"allowlisted workload", http.MethodPost, create, service, true, false, http.StatusNoContent, 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			calls := 0
			check := func(context.Context) (bool, error) {
				calls++
				if tc.unavailable {
					return false, errors.New("unavailable")
				}
				return tc.grant, nil
			}
			mux := goahttp.NewMuxer()
			mux.Use(Authorization(policy, check))
			mux.Handle(tc.method, tc.path, func(w http.ResponseWriter, r *http.Request) {
				require.Equal(t, tc.user.Browser && tc.method == http.MethodPost, devbuildauth.BrowserCreatePermitted(r.Context()))
				w.WriteHeader(http.StatusNoContent)
			})
			r := httptest.NewRequest(tc.method, tc.path, nil)
			r = r.WithContext(identity.WithUser(r.Context(), tc.user))
			w := httptest.NewRecorder()
			mux.ServeHTTP(w, r)
			require.Equal(t, tc.status, w.Code, w.Body.String())
			require.Equal(t, tc.calls, calls)
		})
	}
}
