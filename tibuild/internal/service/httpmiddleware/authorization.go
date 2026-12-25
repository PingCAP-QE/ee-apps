package httpmiddleware

import (
	"net/http"
	"strings"

	"github.com/PingCAP-QE/ee-apps/shared/go/identity"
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

// Gateway traffic has already passed authzd. Direct build calls require a
// TokenReview identity on the deployment allowlist, including for reads.
func AuthorizeCaller(policy func() authz.Policy) func(http.Handler) http.Handler {
	return func(next http.Handler) http.Handler {
		authorize := authz.LiveMiddleware(policy, next)
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			user, ok := identity.FromContext(r.Context())
			if tibuildidentity.FromGatewayBuildListener(r.Context()) {
				if !scenarioBuild(r) && !legacyBuild(r) && r.Pattern != "GET "+devbuildsvr.CapabilitiesDevbuildPath() {
					http.NotFound(w, r)
					return
				}
				if !ok || !identity.CredentialPresented(r.Context()) || !(user.Service || (user.Browser && scenarioBuild(r))) {
					http.Error(w, "Verified Gateway identity required.", http.StatusUnauthorized)
					return
				}
				next.ServeHTTP(w, r)
				return
			}
			if scenarioBuild(r) || legacyBuild(r) {
				if !ok || !user.Service || !identity.CredentialPresented(r.Context()) {
					http.Error(w, "Service account required.", http.StatusUnauthorized)
					return
				}
				if !policy().PrincipalAllowed(user) {
					http.Error(w, "Service account is not allowed.", http.StatusForbidden)
					return
				}
				next.ServeHTTP(w, r)
				return
			}
			if r.Method == http.MethodGet && (r.URL.Path == "/healthz" || r.URL.Path == "/livez") {
				next.ServeHTTP(w, r)
				return
			}
			authorize.ServeHTTP(w, r)
		})
	}
}
