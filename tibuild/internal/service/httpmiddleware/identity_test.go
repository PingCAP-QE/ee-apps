package httpmiddleware

import (
	"context"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/PingCAP-QE/ee-apps/shared/go/identity"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/config"
	"github.com/stretchr/testify/require"
	goahttp "goa.design/goa/v3/http"
)

type callerCredentialFunc func(context.Context, string) (identity.User, error)

func (f callerCredentialFunc) Verify(ctx context.Context, token string) (identity.User, error) {
	return f(ctx, token)
}

func TestTiBuildCallerIdentityKeepsFallbackAndBrowserPolicyLocal(t *testing.T) {
	dev := identity.User{Email: "dev@example.com"}
	credentials := identity.Credentials{
		BrowserOIDC: callerCredentialFunc(func(_ context.Context, token string) (identity.User, error) {
			if token == "good-browser-token" {
				return dev, nil
			}
			return identity.User{}, identity.ErrNotAuthenticated
		}),
		ServiceAccount: callerCredentialFunc(func(_ context.Context, token string) (identity.User, error) {
			if token == "good-workload-token" {
				return identity.User{Email: "serviceaccount:chatops-lark:chatops-lark", Service: true}, nil
			}
			return identity.User{}, identity.ErrNotAuthenticated
		}),
	}
	for _, tc := range []struct {
		name, method, path, marker, bearer, browser string
		email                                       string
		status                                      int
	}{
		{"local fallback", http.MethodGet, "/web", "", "", "", "local@example.com", http.StatusNoContent},
		{"direct service", http.MethodPost, "/api/v2/devbuilds", "", "Bearer good-workload-token", "", "serviceaccount:chatops-lark:chatops-lark", http.StatusNoContent},
		{"invalid direct credential", http.MethodPost, "/api/v2/devbuilds", "", "Bearer invalid", "", "", http.StatusNoContent},
		{"browser read", http.MethodGet, "/api/v2/me", "", "", "good-browser-token", dev.Email, http.StatusNoContent},
		{"browser create", http.MethodPost, "/api/v2/devbuilds", "web", "", "good-browser-token", dev.Email, http.StatusNoContent},
		{"browser create cannot use the local fallback", http.MethodPost, "/api/v2/devbuilds", "web", "", "", "", http.StatusUnauthorized},
		{"mixed credentials on browser create", http.MethodPost, "/api/v2/devbuilds", "web", "Bearer good-workload-token", "good-browser-token", "", http.StatusUnauthorized},
		{"browser token cannot authenticate a rerun", http.MethodPost, "/api/v2/devbuilds/42/rerun", "web", "", "good-browser-token", "", http.StatusNoContent},
	} {
		t.Run(tc.name, func(t *testing.T) {
			called := false
			mux := goahttp.NewMuxer()
			mux.Use(tibuildCallerMiddleware(config.IdentityHeaders{}, config.Identity{
				ServiceIdentity: "local@example.com",
			}, credentials))
			mux.Handle(tc.method, tc.path, func(w http.ResponseWriter, r *http.Request) {
				called = true
				actor, ok := identity.FromContext(r.Context())
				require.Equal(t, tc.email != "", ok)
				require.Equal(t, tc.email, actor.Email)
				require.Empty(t, r.Header.Get(browserIDTokenHeader))
				w.WriteHeader(http.StatusNoContent)
			})
			r := httptest.NewRequest(tc.method, tc.path, nil)
			r.Header.Set("X-Tibuild-Client", tc.marker)
			r.Header.Set("Authorization", tc.bearer)
			r.Header.Set(browserIDTokenHeader, tc.browser)
			w := httptest.NewRecorder()
			mux.ServeHTTP(w, r)
			require.Equal(t, tc.status, w.Code)
			require.Equal(t, tc.status == http.StatusNoContent, called)
		})
	}
}
