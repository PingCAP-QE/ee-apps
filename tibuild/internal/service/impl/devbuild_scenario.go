package impl

import (
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent"
	entdevbuild "github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent/devbuild"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent/predicate"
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
