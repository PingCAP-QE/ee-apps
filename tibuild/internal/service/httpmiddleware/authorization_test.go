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
	tibuildidentity "github.com/PingCAP-QE/ee-apps/tibuild/pkg/identity"
	"github.com/stretchr/testify/require"
	goahttp "goa.design/goa/v3/http"
)

func TestSingleListenerDevBuildAuthorization(t *testing.T) {
	const chatops = "serviceaccount:chatops-lark:chatops-lark"
	const publisher = "serviceaccount:ee-cd:tibuild-publisher"
	const browser = "user@example.com"
	credentials := identity.Credentials{
		BrowserOIDC: callerCredentialFunc(func(_ context.Context, token string) (identity.User, error) {
			if token != "browser-id-token" {
				return identity.User{}, identity.ErrNotAuthenticated
			}
			return identity.User{Email: browser, HostedDomain: "pingcap.com"}, nil
		}),
		ServiceAccount: callerCredentialFunc(func(_ context.Context, token string) (identity.User, error) {
			switch token {
			case "chatops-token":
				return identity.User{Email: chatops, Service: true}, nil
			case "publisher-token":
				return identity.User{Email: publisher, Service: true}, nil
			case "unlisted-token":
				return identity.User{Email: "serviceaccount:ee-cd:unlisted", Service: true}, nil
			default:
				return identity.User{}, identity.ErrNotAuthenticated
			}
		}),
	}
	createPath := devbuildsvr.CreateDevbuildPath()
	rerunPath := createPath + "/42/rerun"
	devPath := devbuildsvr.CreateByScenarioDevbuildPath(config.ScenarioDev)
	gsaPath := devbuildsvr.CreateByScenarioDevbuildPath(config.ScenarioGSA)
	hotfixPath := devbuildsvr.CreateByScenarioDevbuildPath(config.ScenarioHotfix)
	for _, tc := range []struct {
		name, path, token, bearer, email string
		status                           int
	}{
		{"verified browser", createPath, "browser-id-token", "", browser, http.StatusNoContent},
		{"rejected browser", createPath, "invalid", "", "", http.StatusUnauthorized},
		{"no credentials", createPath, "", "", "", http.StatusUnauthorized},
		{"chatops", createPath, "", "chatops-token", chatops, http.StatusNoContent},
		{"publisher", createPath, "", "publisher-token", publisher, http.StatusNoContent},
		{"unlisted machine", createPath, "", "unlisted-token", "", http.StatusForbidden},
		{"machine credential has priority", createPath, "browser-id-token", "chatops-token", chatops, http.StatusNoContent},
		{"unlisted machine with browser token", createPath, "browser-id-token", "unlisted-token", "", http.StatusForbidden},
		{"rejected bearer cannot fall back to browser", createPath, "browser-id-token", "invalid", "", http.StatusUnauthorized},
		{"browser token is not a machine bearer", createPath, "", "browser-id-token", "", http.StatusUnauthorized},
		{"browser cannot rerun", rerunPath, "browser-id-token", "", "", http.StatusUnauthorized},
		{"machine can rerun", rerunPath, "", "chatops-token", chatops, http.StatusNoContent},
		{"browser can create via dev path", devPath, "browser-id-token", "", browser, http.StatusNoContent},
		{"browser cannot create via GSA path", gsaPath, "browser-id-token", "", "", http.StatusUnauthorized},
		{"browser cannot create via hotfix path", hotfixPath, "browser-id-token", "", "", http.StatusUnauthorized},
		{"allowlisted machine can create via GSA path", gsaPath, "", "chatops-token", chatops, http.StatusNoContent},
		{"allowlisted machine can create via hotfix path", hotfixPath, "", "chatops-token", chatops, http.StatusNoContent},
		{"unlisted machine cannot create via dev path", devPath, "browser-id-token", "unlisted-token", "", http.StatusForbidden},
		{"unlisted machine cannot create via GSA path", gsaPath, "", "unlisted-token", "", http.StatusForbidden},
	} {
		t.Run(tc.name, func(t *testing.T) {
			called := false
			create := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				called = true
				user, ok := identity.FromContext(r.Context())
				require.True(t, ok)
				require.Equal(t, tc.email, user.Email)
				require.Equal(t, tc.email == browser, user.Browser)
				require.Empty(t, r.Header.Get(browserIDTokenHeader))
				w.WriteHeader(http.StatusNoContent)
			})
			mux := goahttp.NewMuxer()
			mux.Use(newCallerIdentity(config.IdentityHeaders{}, credentials))
			mux.Use(AuthorizeCaller(func() authz.Policy {
				return authz.Policy{Mode: authz.ModeEnforce, AllowPrincipals: []string{chatops, publisher}}
			}))
			devbuildsvr.MountCreateHandler(mux, create)
			devbuildsvr.MountCreateByScenarioHandler(mux, create)
			mux.Handle(http.MethodPost, createPath+"/{id}/rerun", create.ServeHTTP)

			req := httptest.NewRequest(http.MethodPost, tc.path, nil)
			req.Header.Set(browserIDTokenHeader, tc.token)
			req.Header.Set("X-User-Email", browser)
			if tc.bearer != "" {
				req.Header.Set("Authorization", "Bearer "+tc.bearer)
			}
			response := httptest.NewRecorder()
			mux.ServeHTTP(response, req)
			require.Equal(t, tc.status, response.Code, response.Body.String())
			require.Equal(t, tc.email != "", called)
		})
	}
}

func TestGatewayBuildListenerOnlyServesRestrictedBrowserRoutes(t *testing.T) {
	gsa := devbuildsvr.CreateByScenarioDevbuildPath(config.ScenarioGSA)
	hotfix := devbuildsvr.CreateByScenarioDevbuildPath(config.ScenarioHotfix)
	legacy := devbuildsvr.CreateDevbuildPath()
	const browserToken = "verified-browser"
	credentials := identity.Credentials{BrowserOIDC: callerCredentialFunc(func(_ context.Context, token string) (identity.User, error) {
		if token != browserToken {
			return identity.User{}, identity.ErrNotAuthenticated
		}
		return identity.User{Email: "reader@example.com", HostedDomain: "pingcap.com"}, nil
	})}
	mux := goahttp.NewMuxer()
	mux.Use(newCallerIdentity(config.IdentityHeaders{}, credentials))
	mux.Use(AuthorizeCaller(func() authz.Policy { return authz.Policy{Mode: authz.ModeEnforce} }))
	handler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusNoContent)
	})
	devbuildsvr.MountCreateHandler(mux, handler)
	devbuildsvr.MountCreateByScenarioHandler(mux, handler)
	devbuildsvr.MountListByScenarioHandler(mux, handler)
	devbuildsvr.MountGetByScenarioHandler(mux, handler)
	for _, tc := range []struct {
		method, path, token string
		status              int
	}{
		{http.MethodPost, gsa, browserToken, http.StatusNoContent},
		{http.MethodPost, hotfix, browserToken, http.StatusNoContent},
		{http.MethodGet, gsa, browserToken, http.StatusNoContent},
		{http.MethodGet, gsa + "/42", browserToken, http.StatusNoContent},
		{http.MethodPost, gsa, "", http.StatusUnauthorized},
		{http.MethodPost, hotfix, "invalid", http.StatusUnauthorized},
		{http.MethodPost, legacy, browserToken, http.StatusNotFound},
		{http.MethodGet, hotfix, browserToken, http.StatusNotFound},
	} {
		t.Run(tc.method+" "+tc.path+" "+tc.token, func(t *testing.T) {
			ctx := tibuildidentity.WithGatewayBuildListener(t.Context())
			req := httptest.NewRequestWithContext(ctx, tc.method, tc.path, nil)
			req.Header.Set(browserIDTokenHeader, tc.token)
			rec := httptest.NewRecorder()
			mux.ServeHTTP(rec, req)
			require.Equal(t, tc.status, rec.Code, rec.Body.String())
		})
	}
}

func TestBusinessRoutesRequireVerifiedCaller(t *testing.T) {
	const sa = "serviceaccount:ee-cd:tibuild-publisher"
	credentials := identity.Credentials{
		BrowserOIDC: callerCredentialFunc(func(_ context.Context, token string) (identity.User, error) {
			if token == "external" {
				return identity.User{Email: "reader@pingcap.com", HostedDomain: "example.com"}, nil
			}
			if token == "valid" {
				return identity.User{Email: "reader@pingcap.com", HostedDomain: "pingcap.com"}, nil
			}
			return identity.User{}, identity.ErrNotAuthenticated
		}),
		ServiceAccount: callerCredentialFunc(func(_ context.Context, token string) (identity.User, error) {
			switch token {
			case "publisher":
				return identity.User{Service: true, Email: sa}, nil
			case "other":
				return identity.User{Service: true, Email: "serviceaccount:ee-cd:other"}, nil
			}
			return identity.User{}, identity.ErrNotAuthenticated
		}),
	}
	for _, mode := range []authz.Mode{authz.ModeEnforce, authz.ModeObserve, authz.ModeOff} {
		mux := goahttp.NewMuxer()
		mux.Use(newCallerIdentity(config.IdentityHeaders{}, credentials))
		mux.Use(AuthorizeCaller(func() authz.Policy { return authz.Policy{Mode: mode, AllowPrincipals: []string{sa}} }))
		for _, route := range []string{"/healthz", "/livez", "/api/v2/devbuilds", "/api/v2/devbuilds/42", "/api/v2/publish/units", "/api/v2/hotfix/tidbx/tag"} {
			for _, method := range []string{"GET", "HEAD", "POST", "OPTIONS"} {
				mux.Handle(method, route, func(w http.ResponseWriter, _ *http.Request) {
					w.Header().Set("Handled", "yes")
					w.WriteHeader(http.StatusNoContent)
				})
			}
		}
		for _, tc := range []struct {
			method, path, bearer, browser string
			status                        int
		}{
			{"GET", "/healthz", "", "", 204},
			{"GET", "/livez", "", "", 204},
			{"GET", "/api/v2/devbuilds", "", "", 401},
			{"GET", "/api/v2/devbuilds/42", "", "invalid", 401},
			{"GET", "/api/v2/publish/units", "Bearer bad", "valid", 401},
			{"GET", "/api/v2/hotfix/tidbx/tag", "", "", 401},
			{"HEAD", "/api/v2/devbuilds", "", "", 401},
			{"OPTIONS", "/api/v2/devbuilds", "", "", 401},
			{"GET", "/api/v2/devbuilds", "", "external", 403},
			{"GET", "/api/v2/devbuilds", "", "valid", 204},
			{"HEAD", "/api/v2/devbuilds", "", "valid", 204},
			{"GET", "/api/v2/devbuilds", "Bearer publisher", "", 204},
			{"GET", "/api/v2/devbuilds", "Bearer other", "", 204},
			{"HEAD", "/api/v2/devbuilds", "Bearer other", "", 204},
			{"POST", "/api/v2/devbuilds", "", "", 401},
		} {
			t.Run(string(mode)+"/"+tc.method+tc.path, func(t *testing.T) {
				req := httptest.NewRequest(tc.method, tc.path, nil)
				req.Header.Set("Authorization", tc.bearer)
				req.Header.Set(browserIDTokenHeader, tc.browser)
				req.Header.Set("X-User-Email", sa)
				rec := httptest.NewRecorder()
				mux.ServeHTTP(rec, req)
				require.Equal(t, tc.status, rec.Code)
				require.Equal(t, tc.status == 204, rec.Header().Get("Handled") == "yes")
			})
		}
	}
}
