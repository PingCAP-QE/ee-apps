package httpmiddleware

import (
	"context"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/PingCAP-QE/ee-apps/shared/go/identity"
	devbuildsvr "github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/http/devbuild/server"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/authz"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/config"
	"github.com/stretchr/testify/require"
	goahttp "goa.design/goa/v3/http"
)

func TestBrowserCreateIsolatedFromDirectAPI(t *testing.T) {
	const serviceEmail = "serviceaccount:chatops-lark:chatops-lark"
	const browserEmail = "user@example.com"
	authenticate := tibuildCallerMiddleware(config.IdentityHeaders{}, config.Identity{}, identity.Credentials{
		BrowserOIDC: callerCredentialFunc(func(_ context.Context, token string) (identity.User, error) {
			if token != "browser-id-token" {
				return identity.User{}, identity.ErrNotAuthenticated
			}
			return identity.User{Email: browserEmail}, nil
		}),
		ServiceAccount: callerCredentialFunc(func(_ context.Context, token string) (identity.User, error) {
			if token != "workload-token" {
				return identity.User{}, identity.ErrNotAuthenticated
			}
			return identity.User{Email: serviceEmail, Service: true}, nil
		}),
	})
	path := devbuildsvr.CreateDevbuildPath()
	for _, tc := range []struct {
		name, method, path, marker, token, bearer, email string
		gateway                                          bool
		status                                           int
	}{
		{"verified session on Gateway listener", "POST", path, "web", "browser-id-token", "", browserEmail, true, http.StatusNoContent},
		{"invalid session on Gateway listener", "POST", path, "web", "invalid", "", "", true, http.StatusUnauthorized},
		{"no session on Gateway listener", "POST", path, "web", "", "", "", true, http.StatusUnauthorized},
		{"missing marker on Gateway listener", "POST", path, "", "browser-id-token", "", "", true, http.StatusUnauthorized},
		{"mixed credentials on Gateway listener", "POST", path, "web", "browser-id-token", "workload-token", "", true, http.StatusUnauthorized},
		{"other write on Gateway listener", "POST", path + "/42/rerun", "web", "browser-id-token", "", "", true, http.StatusNotFound},
		{"read on Gateway listener", "GET", path, "web", "browser-id-token", "", "", true, http.StatusMethodNotAllowed},
		{"browser session on direct listener", "POST", path, "web", "browser-id-token", "", "", false, http.StatusForbidden},
		{"unmarked browser session on direct listener", "POST", path, "", "browser-id-token", "", "", false, http.StatusForbidden},
		{"marked workload on direct listener", "POST", path, "web", "", "workload-token", "", false, http.StatusForbidden},
		{"no credentials on direct listener", "POST", path, "", "", "", "", false, http.StatusUnauthorized},
		{"workload on direct listener", "POST", path, "", "", "workload-token", serviceEmail, false, http.StatusNoContent},
	} {
		t.Run(tc.name, func(t *testing.T) {
			called := false
			create := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				called = true
				user, ok := identity.FromContext(r.Context())
				require.True(t, ok)
				require.Equal(t, tc.email, user.Email)
				require.Equal(t, tc.gateway, user.Browser)
				require.Empty(t, r.Header.Get(browserIDTokenHeader))
				w.WriteHeader(http.StatusNoContent)
			})
			var handler http.Handler
			if tc.gateway {
				handler = BrowserCreateMux(func(h http.Handler) http.Handler { return h }, authenticate, create)
			} else {
				mux := goahttp.NewMuxer()
				mux.Use(RejectBrowserCreate)
				mux.Use(authenticate)
				mux.Use(authz.Policy{Mode: authz.ModeEnforce, AllowPrincipals: []string{serviceEmail}}.Middleware)
				devbuildsvr.MountCreateHandler(mux, create)
				handler = mux
			}
			req := httptest.NewRequest(tc.method, tc.path, nil)
			req.Header.Set("X-Tibuild-Client", tc.marker)
			req.Header.Set(browserIDTokenHeader, tc.token)
			req.Header.Set("X-User-Email", "claimed@example.com")
			if tc.bearer != "" {
				req.Header.Set("Authorization", "Bearer "+tc.bearer)
			}
			response := httptest.NewRecorder()
			handler.ServeHTTP(response, req)
			require.Equal(t, tc.status, response.Code, response.Body.String())
			require.Equal(t, tc.email != "", called)
		})
	}
}
