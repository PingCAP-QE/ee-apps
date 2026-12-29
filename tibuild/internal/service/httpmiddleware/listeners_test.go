package httpmiddleware

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/PingCAP-QE/ee-apps/shared/go/identity"
	accountsvr "github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/http/account/server"
	devbuildsvr "github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/http/devbuild/server"
	hotfixsvr "github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/http/hotfix/server"
	publishsvr "github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/http/publish/server"
	tidbcloudsvr "github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/http/tidbcloud/server"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/authz"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/config"
	"github.com/stretchr/testify/require"
	goahttp "goa.design/goa/v3/http"
)

func TestSplitListeners(t *testing.T) {
	const chat = "serviceaccount:chatops-lark:chatops-lark"
	const delivery = "serviceaccount:ee-cd:tibuild-publisher"
	const google = "eyJhbGciOiJub25lIn0.eyJpc3MiOiJodHRwczovL2FjY291bnRzLmdvb2dsZS5jb20ifQ.signature"
	verifier := func(tokens map[string]string, service bool) callerCredentialFunc {
		return func(_ context.Context, raw string) (identity.User, error) {
			email, ok := tokens[raw]
			if !ok {
				return identity.User{}, identity.ErrNotAuthenticated
			}
			return identity.User{Email: email, Service: service}, nil
		}
	}
	credentials := identity.Credentials{
		OIDCIssuer: "https://accounts.google.com", OIDC: verifier(map[string]string{google: "ci@example.iam.gserviceaccount.com"}, true),
		BrowserOIDC:    verifier(map[string]string{"session": "reader@example.com"}, false),
		ServiceAccount: verifier(map[string]string{"chat": chat, "delivery": delivery, "other": "serviceaccount:ci:other"}, true),
	}
	// Legacy settings must not weaken either listener.
	policy := authz.Policy{Mode: authz.ModeOff, AllowPrincipals: []string{chat, delivery, "serviceaccount:ci:other"}, AllowRoutes: map[string][]string{
		chat:     {"POST /api/v2/builds/dev", "POST /api/v2/builds/hotfix", "POST /api/v2/hotfix/bump-tag-for-tidbx"},
		delivery: {"POST /api/v2/publish/images", "POST /api/v2/publish/tiup/delivery-by-rules", "POST /api/v2/tidbcloud/sync-kernel-images", "POST /api/v2/tidbcloud/tidbx-component-image-builds", "GET /api/v2/publish/units/{id}"},
	}}
	mux := goahttp.NewMuxer()
	mux.Use(newCallerIdentity(config.IdentityHeaders{}, config.Identity{TrustedHeaders: true, ServiceIdentity: chat}, true, credentials))
	mux.Use(AuthorizeCaller(true, func() authz.Policy { return policy }))
	ok := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(204) })
	accountsvr.MountMeHandler(mux, ok)
	devbuildsvr.MountCapabilitiesHandler(mux, ok)
	devbuildsvr.MountCreateByScenarioHandler(mux, ok)
	devbuildsvr.MountCreateHandler(mux, ok)
	hotfixsvr.MountBumpTagForTidbxHandler(mux, ok)
	publishsvr.MountPublishImagesHandler(mux, ok)
	publishsvr.MountDeliveryByRulesHandler(mux, ok)
	publishsvr.MountGetUnitHandler(mux, ok)
	publishsvr.MountListUnitsHandler(mux, ok)
	publishsvr.MountRetryUnitHandler(mux, ok)
	tidbcloudsvr.MountRequestSyncKernelImageHandler(mux, ok)
	tidbcloudsvr.MountAddTidbxImageTagInTcmsHandler(mux, ok)
	mux.Handle("GET", "/healthz", ok)
	local := httptest.NewServer(mux)
	defer local.Close()
	gateway := httptest.NewServer(GatewayHandler(mux))
	defer gateway.Close()
	for _, tc := range []struct {
		server                 *httptest.Server
		bearer, browser, route string
		want                   int
	}{
		{local, "chat", "", "POST /api/v2/builds/dev", 204},
		{local, "chat", "", "POST /api/v2/builds/hotfix", 204},
		{local, "chat", "", "POST /api/v2/hotfix/bump-tag-for-tidbx", 204},
		{local, "chat", "", "POST /api/v2/builds/gsa", 403},
		{local, "chat", "", "POST /api/v2/builds/refresh", 403},
		{local, "chat", "", "POST /api/v2/devbuilds", 403},
		{local, "chat", "", "POST /api/v2/publish/images", 403},
		{local, "delivery", "", "POST /api/v2/builds/dev", 403},
		{local, "delivery", "", "POST /api/v2/publish/images", 204},
		{local, "delivery", "", "POST /api/v2/publish/tiup/delivery-by-rules", 204},
		{local, "delivery", "", "POST /api/v2/tidbcloud/sync-kernel-images", 204},
		{local, "delivery", "", "POST /api/v2/tidbcloud/tidbx-component-image-builds", 204},
		{local, "delivery", "", "GET /api/v2/publish/units/42", 204},
		{local, "delivery", "", "GET /api/v2/publish/units", 403},
		{local, "delivery", "", "POST /api/v2/publish/units/42/retry", 403},
		{local, "other", "", "GET /api/v2/publish/units/42", 403},
		{local, "other", "", "POST /api/v2/builds/dev", 403},
		{local, "", "", "GET /healthz", 204},
		{local, "", "", "POST /api/v2/builds/dev", 401},
		{local, google, "", "POST /api/v2/publish/images", 401},
		{local, "", "session", "GET /api/v2/me", 401},
		{gateway, "delivery", "", "POST /api/v2/publish/images", 401},
		{gateway, "", "", "POST /api/v2/publish/images", 401},
		{gateway, google, "", "POST /api/v2/publish/images", 204},
		{gateway, google, "", "GET /api/v2/publish/units/42", 204},
		{gateway, google, "", "POST /api/v2/hotfix/bump-tag-for-tidbx", 204},
		{gateway, "", "session", "GET /api/v2/me", 204},
		{gateway, "", "session", "GET /api/v2/devbuilds/capabilities", 204},
		{gateway, "", "session", "POST /api/v2/builds/dev", 204},
		{gateway, "", "session", "POST /api/v2/publish/images", 401},
		{gateway, "invalid", "session", "GET /api/v2/me", 401},
	} {
		method, path, _ := strings.Cut(tc.route, " ")
		req, err := http.NewRequestWithContext(t.Context(), method, tc.server.URL+path, nil)
		require.NoError(t, err)
		req.Header.Set("X-User-Email", chat)
		if tc.bearer != "" {
			req.Header.Set("Authorization", "Bearer "+tc.bearer)
		}
		req.Header.Set(browserIDTokenHeader, tc.browser)
		res, err := tc.server.Client().Do(req)
		require.NoError(t, err)
		res.Body.Close()
		require.Equal(t, tc.want, res.StatusCode, "%s gateway=%t caller=%s", tc.route, tc.server == gateway, tc.bearer)
	}
}

// A deployment with a Gateway address must fail closed even before the
// first allow_routes revision arrives. Single-listener deployments can
// continue to use their existing principal grants.
func TestListenerPolicyWithoutRouteGrants(t *testing.T) {
	const account = "serviceaccount:ci:builder"
	credentials := identity.Credentials{ServiceAccount: callerCredentialFunc(func(context.Context, string) (identity.User, error) {
		return identity.User{Email: account, Service: true}, nil
	})}
	policy := func() authz.Policy { return authz.Policy{Mode: authz.ModeEnforce, AllowPrincipals: []string{account}} }
	for _, tc := range []struct {
		name  string
		split bool
		want  int
	}{
		{"single listener", false, http.StatusNoContent},
		{"separate Gateway listener", true, http.StatusForbidden},
	} {
		t.Run(tc.name, func(t *testing.T) {
			mux := goahttp.NewMuxer()
			mux.Use(newCallerIdentity(config.IdentityHeaders{}, config.Identity{}, tc.split, credentials))
			mux.Use(AuthorizeCaller(tc.split, policy))
			ok := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusNoContent) })
			publishsvr.MountGetUnitHandler(mux, ok)
			publishsvr.MountPublishImagesHandler(mux, ok)
			devbuildsvr.MountCreateByScenarioHandler(mux, ok)
			for _, route := range []string{"GET /api/v2/publish/units/42", "POST /api/v2/publish/images", "POST /api/v2/builds/dev"} {
				method, path, _ := strings.Cut(route, " ")
				req := httptest.NewRequest(method, path, nil)
				req.Header.Set("Authorization", "Bearer workload")
				rec := httptest.NewRecorder()
				mux.ServeHTTP(rec, req)
				require.Equal(t, tc.want, rec.Code, route)
			}
		})
	}
}
