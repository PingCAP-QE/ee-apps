package httpmiddleware

import (
	"net/http"
	"strings"

	"github.com/PingCAP-QE/ee-apps/shared/go/identity"
	accountsvr "github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/http/account/server"
	devbuildsvr "github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/http/devbuild/server"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/authz"
	tibuildidentity "github.com/PingCAP-QE/ee-apps/tibuild/pkg/identity"
)

var (
	devbuildCreatePattern = http.MethodPost + " " + devbuildsvr.CreateDevbuildPath()
	scenarioCreatePattern = http.MethodPost + " " + devbuildsvr.CreateByScenarioDevbuildPath("{scenario}")
	scenarioRerunPattern  = http.MethodPost + " " + strings.TrimSuffix(devbuildsvr.RerunDevbuildPath("{scenario}", 0), "/0/rerun") + "/{id}/rerun"
	scenarioListPattern   = http.MethodGet + " " + devbuildsvr.ListByScenarioDevbuildPath("{scenario}")
	scenarioGetPattern    = http.MethodGet + " " + strings.TrimSuffix(devbuildsvr.GetByScenarioDevbuildPath("{scenario}", 0), "/0") + "/{id}"
)

func scenarioBuild(r *http.Request) bool {
	switch r.Pattern {
	case scenarioCreatePattern, scenarioRerunPattern, scenarioListPattern, scenarioGetPattern:
		return true
	}
	return false
}

func legacyBuild(r *http.Request) bool {
	switch r.Pattern {
	case devbuildCreatePattern, "GET " + devbuildsvr.ListDevbuildPath(), "GET " + devbuildsvr.ListDevbuildPath() + "/{id}":
		return true
	}
	return false
}

// AuthorizeCaller delegates Gateway permissions to authzd. TiBuild verifies
// the forwarded credential and keeps browser credentials off machine APIs.
func AuthorizeCaller(clusterOnly bool, policy func() authz.Policy) func(http.Handler) http.Handler {
	return func(next http.Handler) http.Handler {
		legacy := authz.LiveMiddleware(policy, next)
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			user, ok := identity.FromContext(r.Context())
			verified := ok && identity.CredentialPresented(r.Context())
			if tibuildidentity.FromGatewayBuildListener(r.Context()) {
				browserRoute := scenarioBuild(r) || r.Pattern == "GET "+accountsvr.MeAccountPath() ||
					r.Pattern == "GET "+devbuildsvr.CapabilitiesDevbuildPath()
				if !strings.HasPrefix(r.URL.Path, "/api/v2/") {
					http.NotFound(w, r)
					return
				}
				if !verified || !(user.Service || (user.Browser && browserRoute)) {
					http.Error(w, "Verified Gateway identity required.", http.StatusUnauthorized)
					return
				}
				next.ServeHTTP(w, r)
				return
			}
			if r.Method == http.MethodGet && (r.URL.Path == "/healthz" || r.URL.Path == "/livez") {
				next.ServeHTTP(w, r)
				return
			}
			current := policy()
			// A new policy may arrive before the Deployment rolls. Honor scoped
			// accounts immediately, even on a replica still serving mixed traffic.
			_, scoped := current.AllowRoutes[user.Email]
			if !clusterOnly && !scoped && !scenarioBuild(r) && !legacyBuild(r) {
				legacy.ServeHTTP(w, r)
				return
			}
			if !verified || !user.Service {
				http.Error(w, "Service account required.", http.StatusUnauthorized)
				return
			}
			allowed := current.RouteAllowed(user.Email, r)
			if !clusterOnly && !scoped {
				allowed = current.PrincipalAllowed(user)
			}
			if !allowed {
				http.Error(w, "Service account route is not allowed.", http.StatusForbidden)
				return
			}
			next.ServeHTTP(w, r)
		})
	}
}
