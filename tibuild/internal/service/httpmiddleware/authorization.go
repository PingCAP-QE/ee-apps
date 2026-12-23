package httpmiddleware

import (
	"net/http"

	"github.com/PingCAP-QE/ee-apps/shared/go/identity"
	devbuildsvr "github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/http/devbuild/server"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/authz"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/config"
)

var (
	devbuildCreatePattern = http.MethodPost + " " + devbuildsvr.CreateDevbuildPath()
	scenarioCreatePattern = http.MethodPost + " " + devbuildsvr.CreateByScenarioDevbuildPath("{scenario}")
	devScenarioCreatePath = devbuildsvr.CreateByScenarioDevbuildPath(config.ScenarioDev)
)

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
			if user, ok := identity.FromContext(r.Context()); ok && user.Browser && browserDevbuildCreate(r) {
				next.ServeHTTP(w, r)
				return
			}
			authorize.ServeHTTP(w, r)
		})
	}
}
