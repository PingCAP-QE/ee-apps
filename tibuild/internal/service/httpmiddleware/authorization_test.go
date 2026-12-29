package httpmiddleware

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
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
			return identity.User{Email: browser}, nil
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
	rerunPath := devbuildsvr.RerunDevbuildPath(config.ScenarioDev, 42)
	devPath := devbuildsvr.CreateByScenarioDevbuildPath(config.ScenarioDev)
	gsaPath := devbuildsvr.CreateByScenarioDevbuildPath(config.ScenarioGSA)
	hotfixPath := devbuildsvr.CreateByScenarioDevbuildPath(config.ScenarioHotfix)
	for _, tc := range []struct {
		name, path, token, bearer, email string
		status                           int
	}{
		{"verified browser", createPath, "browser-id-token", "", "", http.StatusUnauthorized},
		{"rejected browser", createPath, "invalid", "", "", http.StatusUnauthorized},
		{"no credentials", createPath, "", "", "", http.StatusUnauthorized},
		{"chatops", createPath, "", "chatops-token", chatops, http.StatusNoContent},
		{"publisher", createPath, "", "publisher-token", publisher, http.StatusNoContent},
		{"unlisted machine", createPath, "", "unlisted-token", "", http.StatusForbidden},
		{"machine credential has priority", createPath, "browser-id-token", "chatops-token", chatops, http.StatusNoContent},
		{"unlisted machine with browser token", createPath, "browser-id-token", "unlisted-token", "", http.StatusForbidden},
		{"rejected bearer cannot fall back to browser", createPath, "browser-id-token", "invalid", "", http.StatusUnauthorized},
		{"browser token is not a machine bearer", createPath, "", "browser-id-token", "", http.StatusUnauthorized},
		{"browser cannot rerun dev directly", rerunPath, "browser-id-token", "", "", http.StatusUnauthorized},
		{"browser cannot rerun hotfix directly", hotfixPath + "/42/rerun", "browser-id-token", "", "", http.StatusUnauthorized},
		{"browser cannot rerun gsa directly", gsaPath + "/42/rerun", "browser-id-token", "", "", http.StatusUnauthorized},
		{"machine can rerun", rerunPath, "", "chatops-token", chatops, http.StatusNoContent},
		{"browser cannot create dev directly", devPath, "browser-id-token", "", "", http.StatusUnauthorized},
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
			mux.Use(newCallerIdentity(config.IdentityHeaders{}, config.Identity{}, false, credentials))
			mux.Use(AuthorizeCaller(false, func() authz.Policy {
				return authz.Policy{Mode: authz.ModeEnforce, AllowPrincipals: []string{chatops, publisher}}
			}))
			devbuildsvr.MountCreateHandler(mux, create)
			devbuildsvr.MountCreateByScenarioHandler(mux, create)
			devbuildsvr.MountRerunHandler(mux, create)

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

func TestGatewayBuildListener(t *testing.T) {
	refresh := devbuildsvr.CreateByScenarioDevbuildPath(config.ScenarioRefresh)
	gsa := devbuildsvr.CreateByScenarioDevbuildPath(config.ScenarioGSA)
	hotfix := devbuildsvr.CreateByScenarioDevbuildPath(config.ScenarioHotfix)
	legacy := devbuildsvr.CreateDevbuildPath()
	const browserToken = "verified-browser"
	credentials := identity.Credentials{BrowserOIDC: callerCredentialFunc(func(_ context.Context, token string) (identity.User, error) {
		if token != browserToken {
			return identity.User{}, identity.ErrNotAuthenticated
		}
		return identity.User{Email: "reader@example.com"}, nil
	})}
	mux := goahttp.NewMuxer()
	mux.Use(newCallerIdentity(config.IdentityHeaders{}, config.Identity{}, false, credentials))
	mux.Use(AuthorizeCaller(false, func() authz.Policy { return authz.Policy{Mode: authz.ModeEnforce} }))
	handler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusNoContent)
	})
	devbuildsvr.MountCreateHandler(mux, handler)
	devbuildsvr.MountCreateByScenarioHandler(mux, handler)
	devbuildsvr.MountListByScenarioHandler(mux, handler)
	devbuildsvr.MountGetByScenarioHandler(mux, handler)
	devbuildsvr.MountRerunHandler(mux, handler)
	for _, tc := range []struct {
		method, path, token string
		status              int
	}{
		{http.MethodPost, refresh, browserToken, http.StatusNoContent},
		{http.MethodGet, refresh, browserToken, http.StatusNoContent},
		{http.MethodGet, refresh + "/42", browserToken, http.StatusNoContent},
		{http.MethodPost, refresh + "/42/rerun", browserToken, http.StatusNoContent},
		{http.MethodPost, gsa + "/42/rerun", browserToken, http.StatusNoContent},
		{http.MethodPost, hotfix + "/42/rerun", browserToken, http.StatusNoContent},
		{http.MethodPost, devbuildsvr.RerunDevbuildPath(config.ScenarioDev, 42), browserToken, http.StatusNoContent},
		{http.MethodPost, refresh + "/42/rerun", "", http.StatusUnauthorized},
		{http.MethodPost, gsa, browserToken, http.StatusNoContent},
		{http.MethodPost, hotfix, browserToken, http.StatusNoContent},
		{http.MethodGet, gsa, browserToken, http.StatusNoContent},
		{http.MethodGet, gsa + "/42", browserToken, http.StatusNoContent},
		{http.MethodPost, gsa, "", http.StatusUnauthorized},
		{http.MethodPost, hotfix, "invalid", http.StatusUnauthorized},
		{http.MethodPost, legacy, browserToken, http.StatusUnauthorized},
		{http.MethodGet, hotfix, browserToken, http.StatusNoContent},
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

func TestReadAuthentication(t *testing.T) {
	verify := callerCredentialFunc(func(_ context.Context, token string) (identity.User, error) {
		if token != "valid" {
			return identity.User{}, identity.ErrNotAuthenticated
		}
		return identity.User{Email: "reader@example.com"}, nil
	})
	mux := goahttp.NewMuxer()
	mux.Use(newCallerIdentity(config.IdentityHeaders{}, config.Identity{
		TrustedHeaders: true, ServiceIdentity: "fallback@example.com",
	}, false, identity.Credentials{BrowserOIDC: verify, ServiceAccount: verify}))
	mux.Use(AuthorizeCaller(false, func() authz.Policy { return authz.Policy{Mode: authz.ModeEnforce} }))
	const path = "/api/v2/me"
	ok := func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusNoContent) }
	for _, method := range []string{"GET", "HEAD", "OPTIONS"} {
		mux.Handle(method, path, ok)
	}
	mux.Handle("GET", "/healthz", ok)
	mux.Handle("GET", "/livez", ok)
	for _, tc := range []struct {
		method, path, bearer, browser, asserted string
		want                                    int
	}{
		{"GET", path, "", "", "", 401},
		{"GET", path, "", "", "reader@example.com", 401},
		{"GET", path, "Bearer invalid", "valid", "", 401},
		{"GET", path, "Bearer valid", "", "", 204},
		{"GET", path, "", "valid", "", 204},
		{"HEAD", path, "", "", "", 401},
		{"HEAD", path, "Bearer valid", "", "", 204},
		{"OPTIONS", path, "", "", "", 401},
		{"GET", "/healthz", "", "", "", 204},
		{"GET", "/livez", "", "", "", 204},
	} {
		req := httptest.NewRequest(tc.method, tc.path, nil)
		req.Header.Set("Authorization", tc.bearer)
		req.Header.Set(browserIDTokenHeader, tc.browser)
		req.Header.Set("X-User-Email", tc.asserted)
		rec := httptest.NewRecorder()
		mux.ServeHTTP(rec, req)
		require.Equal(t, tc.want, rec.Code, "%+v", tc)
	}
}

func TestBuildIngressMatrix(t *testing.T) {
	const google = "eyJhbGciOiJub25lIn0.eyJpc3MiOiJodHRwczovL2FjY291bnRzLmdvb2dsZS5jb20ifQ.signature"
	verify := func(token, email string, service bool) callerCredentialFunc {
		return func(_ context.Context, raw string) (identity.User, error) {
			if raw != token {
				return identity.User{}, identity.ErrNotAuthenticated
			}
			return identity.User{Email: email, Service: service}, nil
		}
	}
	const ksa = "serviceaccount:ci:builder"
	mux := goahttp.NewMuxer()
	mux.Use(newCallerIdentity(config.IdentityHeaders{}, config.Identity{}, false, identity.Credentials{
		OIDCIssuer: "https://accounts.google.com", OIDC: verify(google, "builder@example.com", true),
		BrowserOIDC: verify("browser", "reader@example.com", false),
		ServiceAccount: callerCredentialFunc(func(ctx context.Context, token string) (identity.User, error) {
			if token == "unlisted" {
				return identity.User{Email: "serviceaccount:ci:other", Service: true}, nil
			}
			return verify("ksa", ksa, true)(ctx, token)
		}),
	}))
	mux.Use(AuthorizeCaller(false, func() authz.Policy { return authz.Policy{Mode: authz.ModeEnforce, AllowPrincipals: []string{ksa}} }))
	ok := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(204) })
	devbuildsvr.MountListByScenarioHandler(mux, ok)
	devbuildsvr.MountGetByScenarioHandler(mux, ok)
	devbuildsvr.MountCreateByScenarioHandler(mux, ok)
	devbuildsvr.MountRerunHandler(mux, ok)
	devbuildsvr.MountListHandler(mux, ok)
	devbuildsvr.MountGetHandler(mux, ok)
	devbuildsvr.MountCreateHandler(mux, ok)
	for _, scenario := range []string{"dev", "gsa", "hotfix", "refresh", "legacy"} {
		path := "/api/v2/builds/" + scenario
		browserStatus := 204
		if scenario == "legacy" {
			path = "/api/v2/devbuilds"
			browserStatus = 401
		}
		for _, op := range []struct{ method, suffix string }{{"GET", ""}, {"GET", "/42"}, {"POST", ""}, {"POST", "/42/rerun"}} {
			if scenario == "legacy" && op.suffix == "/42/rerun" {
				continue
			}
			for _, tc := range []struct {
				gateway         bool
				bearer, browser string
				status          int
			}{
				{true, google, "", 204},
				{true, "", "browser", browserStatus},
				{true, "ksa", "", 401},
				{true, "bad", "browser", 401},
				{false, "ksa", "", 204},
				{false, "unlisted", "", 403},
				{false, google, "", 401},
				{false, "", "browser", 401},
				{false, "", "", 401},
			} {
				ctx := t.Context()
				if tc.gateway {
					ctx = tibuildidentity.WithGatewayBuildListener(ctx)
				}
				req := httptest.NewRequestWithContext(ctx, op.method, path+op.suffix, nil)
				if tc.bearer != "" {
					req.Header.Set("Authorization", "Bearer "+tc.bearer)
				}
				req.Header.Set(browserIDTokenHeader, tc.browser)
				rec := httptest.NewRecorder()
				mux.ServeHTTP(rec, req)
				require.Equal(t, tc.status, rec.Code, "%s %s %+v", op.method, req.URL, tc)
			}
		}
	}
}

func TestDeliveryMutationRoutes(t *testing.T) {
	const account = "serviceaccount:ee-cd:tibuild-publisher"
	allowed := []string{
		"POST /api/v2/publish/tiup/delivery-by-rules",
		"POST /api/v2/publish/images",
		"POST /api/v2/tidbcloud/sync-kernel-images",
		"POST /api/v2/tidbcloud/tidbx-component-image-builds",
	}
	policy := authz.Policy{Mode: authz.ModeEnforce, AllowRoutes: map[string][]string{account: allowed},
		// Even an overlapping broad grant must not undo a scoped restriction.
		AllowPrincipals: []string{account}}
	credentials := identity.Credentials{ServiceAccount: callerCredentialFunc(func(_ context.Context, token string) (identity.User, error) {
		if token != "delivery" {
			return identity.User{}, identity.ErrNotAuthenticated
		}
		return identity.User{Email: account, Service: true}, nil
	})}
	mux := goahttp.NewMuxer()
	mux.Use(newCallerIdentity(config.IdentityHeaders{}, config.Identity{}, false, credentials))
	mux.Use(AuthorizeCaller(false, func() authz.Policy { return policy }))
	handler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(http.StatusNoContent) })
	check := func(route string, want int) {
		method, path, _ := strings.Cut(route, " ")
		req := httptest.NewRequest(method, path, nil)
		req.Header.Set("Authorization", "Bearer delivery")
		rec := httptest.NewRecorder()
		mux.ServeHTTP(rec, req)
		require.Equal(t, want, rec.Code, route)
	}
	blocked := []string{"POST /api/v2/publish/tiup/publish-request", "POST /api/v2/publish/tiup/publish-request-single",
		"POST /api/v2/hotfix", "POST /api/v2/artifact", "POST /api/v2/tidbcloud/other",
		"POST " + devbuildsvr.CreateDevbuildPath(), "PUT /api/v2/publish/images", "POST /api/v2/publish/images/other"}
	for _, route := range append(allowed, blocked...) {
		method, path, _ := strings.Cut(route, " ")
		mux.Handle(method, path, handler)
	}
	for _, route := range allowed {
		check(route, http.StatusNoContent)
	}
	for _, route := range blocked {
		check(route, http.StatusForbidden)
	}
	policy.AllowRoutes[account] = allowed[1:]
	check(allowed[0], http.StatusForbidden)
}
