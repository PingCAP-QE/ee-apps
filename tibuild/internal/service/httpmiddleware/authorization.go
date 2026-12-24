package httpmiddleware

import (
	"net/http"
	"strings"

	"github.com/PingCAP-QE/ee-apps/shared/go/identity"
	devbuildsvr "github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/http/devbuild/server"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/authz"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/config"
	tibuildidentity "github.com/PingCAP-QE/ee-apps/tibuild/pkg/identity"
)

var (
	devbuildCreatePattern = http.MethodPost + " " + devbuildsvr.CreateDevbuildPath()
	scenarioCreatePattern = http.MethodPost + " " + devbuildsvr.CreateByScenarioDevbuildPath("{scenario}")
	devScenarioCreatePath = devbuildsvr.CreateByScenarioDevbuildPath(config.ScenarioDev)
	gsaScenarioPath       = devbuildsvr.ListByScenarioDevbuildPath(config.ScenarioGSA)
	hotfixScenarioPath    = devbuildsvr.CreateByScenarioDevbuildPath(config.ScenarioHotfix)
	scenarioListPattern   = http.MethodGet + " " + devbuildsvr.ListByScenarioDevbuildPath("{scenario}")
	scenarioGetPattern    = http.MethodGet + " " + strings.TrimSuffix(devbuildsvr.GetByScenarioDevbuildPath("{scenario}", 0), "/0") + "/{id}"
)

func restrictedBrowserBuild(r *http.Request) bool {
	switch {
	case r.Pattern == scenarioCreatePattern:
		return r.URL.Path == gsaScenarioPath || r.URL.Path == hotfixScenarioPath
	case r.Pattern == scenarioListPattern:
		return r.URL.Path == gsaScenarioPath
	case r.Pattern == scenarioGetPattern:
		return strings.HasPrefix(r.URL.Path, gsaScenarioPath+"/")
	default:
		return false
	}
}

func browserDevbuildCreate(r *http.Request) bool {
	return r.Pattern == devbuildCreatePattern ||
		(r.Pattern == scenarioCreatePattern && r.URL.Path == devScenarioCreatePath)
}

// AuthorizeCaller applies the live service policy to machine requests. The
// DevBuild create operation also accepts a verified browser identity from
// callers that can reach the Service. Gateway traffic is authorized upstream.
func AuthorizeCaller(policy func() authz.Policy) func(http.Handler) http.Handler {
	return func(next http.Handler) http.Handler {
		authorize := authz.LiveMiddleware(policy, next)
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			gateway := tibuildidentity.FromGatewayBuildListener(r.Context())
			if !gateway && r.Method == http.MethodGet && (r.URL.Path == "/healthz" || r.URL.Path == "/livez") {
				next.ServeHTTP(w, r)
				return
			}
			if gateway && !restrictedBrowserBuild(r) {
				http.NotFound(w, r)
				return
			}
			user, ok := identity.FromContext(r.Context())
			if !ok || (user.Email == "" && user.ID == "") {
				http.Error(w, "Verified identity required.", http.StatusUnauthorized)
				return
			}
			if user.Browser && !authz.WorkspaceBrowser(user) {
				http.Error(w, "Workspace membership required.", http.StatusForbidden)
				return
			}
			if gateway {
				if !user.Browser {
					http.Error(w, "Verified browser identity required.", http.StatusUnauthorized)
					return
				}
				next.ServeHTTP(w, r)
				return
			}
			if user.Browser && browserDevbuildCreate(r) {
				next.ServeHTTP(w, r)
				return
			}
			authorize.ServeHTTP(w, r)
		})
	}
}
