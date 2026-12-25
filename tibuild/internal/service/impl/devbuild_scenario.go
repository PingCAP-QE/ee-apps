package impl

import (
	"context"
	"net/http"

	"github.com/PingCAP-QE/ee-apps/shared/go/identity"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent"
	entdevbuild "github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent/devbuild"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent/predicate"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/devbuild"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/config"
	tibuildidentity "github.com/PingCAP-QE/ee-apps/tibuild/pkg/identity"
)

func normalizeBuildScenario(scenario *string, legacy *bool) (string, error) {
	if scenario == nil {
		if legacy != nil && *legacy {
			return config.ScenarioHotfix, nil
		}
		return config.ScenarioDev, nil
	}
	if !config.ValidScenario(*scenario) {
		return "", devbuildFieldError("scenario", "Choose dev, hotfix, gsa or refresh.")
	}
	if legacy != nil && *legacy != (*scenario == config.ScenarioHotfix) {
		return "", devbuildFieldError("scenario", "scenario conflicts with deprecated isHotfix.")
	}
	return *scenario, nil
}

// Nullable enum preserves historical rows without a destructive backfill.
func recordBuildScenario(record *ent.DevBuild) string {
	if record.Scenario != nil {
		return string(*record.Scenario)
	}
	if record.IsHotfix {
		return config.ScenarioHotfix
	}
	return config.ScenarioDev
}

func scenarioPredicate(scenario string) predicate.DevBuild {
	explicit := entdevbuild.ScenarioEQ(entdevbuild.Scenario(scenario))
	if scenario != config.ScenarioDev && scenario != config.ScenarioHotfix {
		return explicit
	}
	return entdevbuild.Or(explicit, entdevbuild.And(entdevbuild.ScenarioIsNil(), entdevbuild.IsHotfix(scenario == config.ScenarioHotfix)))
}

func requireScenarioAccess(ctx context.Context, scenario string) error {
	if scenario == config.ScenarioGSA || scenario == config.ScenarioRefresh {
		user, ok := identity.FromContext(ctx)
		if !ok || user.Email == "" {
			return &devbuild.DevBuildUnauthorizedError{Code: http.StatusUnauthorized, Message: "Login required for restricted builds."}
		}
		// The refresh gateway is the only deployment route with a scenario grant.
		// The general machine listener has no corresponding per-scenario policy.
		if scenario == config.ScenarioRefresh && !user.Browser {
			return &devbuild.DevBuildForbiddenError{Code: http.StatusForbidden, Message: "Use the Refresh Build browser endpoint."}
		}
		if user.Browser && !tibuildidentity.FromGatewayBuildListener(ctx) {
			return &devbuild.DevBuildForbiddenError{Code: http.StatusForbidden, Message: "Use the authorized builds endpoint."}
		}
	}
	return nil
}
