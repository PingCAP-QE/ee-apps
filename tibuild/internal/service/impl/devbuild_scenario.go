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
)

func normalizeBuildScenario(scenario *string, legacy *bool) (string, error) {
	if scenario == nil {
		if legacy != nil && *legacy {
			return config.ScenarioHotfix, nil
		}
		return config.ScenarioDev, nil
	}
	if !config.ValidScenario(*scenario) {
		return "", devbuildFieldError("scenario", "Choose dev, hotfix or gsa.")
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
	if scenario == config.ScenarioGSA {
		return explicit
	}
	return entdevbuild.Or(explicit, entdevbuild.And(entdevbuild.ScenarioIsNil(), entdevbuild.IsHotfix(scenario == config.ScenarioHotfix)))
}

func (cfg devbuildProducts) registryForScenario(scenario string) (string, error) {
	if !config.ValidScenario(scenario) {
		return "", devbuildFieldError("scenario", "Unknown build scenario.")
	}
	base := cfg.policy.EffectiveScenarioRegistries()[scenario]
	if base == "" {
		return "", devbuildFieldError("scenario", "This build scenario has no configured GAR destination.")
	}
	return base, nil
}

// Until the registered-source adapter is connected, a new enum value must not
// run through the public/App-token checkout path, even when its GAR exists.
func requireConnectedScenario(scenario string) error {
	if scenario == config.ScenarioGSA {
		return devbuildFieldError("scenario", "GSA requires the registered private-source build adapter, which is not enabled yet.")
	}
	return nil
}

func requireScenarioRead(ctx context.Context, scenario string) error {
	if scenario == config.ScenarioGSA {
		user, ok := identity.FromContext(ctx)
		if !ok || user.Email == "" {
			return &devbuild.DevBuildUnauthorizedError{Code: http.StatusUnauthorized, Message: "Login required to read GSA builds."}
		}
	}
	return nil
}
