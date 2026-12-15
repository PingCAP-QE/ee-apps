package config

import (
	"fmt"
	"regexp"
)

const (
	ScenarioDev    = "dev"
	ScenarioHotfix = "hotfix"
	ScenarioGSA    = "gsa"
)

var garBase = regexp.MustCompile(`^[a-z0-9-]+-docker\.pkg\.dev/[a-z0-9][a-z0-9-]*/[a-z0-9][a-z0-9._-]*$`)

// EffectiveScenarioRegistries preserves old installations when the mapping is
// absent. An explicitly configured map is authoritative, including omissions;
// GSA never defaults to another scenario's public destination.
func (d DevBuild) EffectiveScenarioRegistries() map[string]string {
	if d.ScenarioRegistries == nil {
		return map[string]string{
			ScenarioDev:    "us-docker.pkg.dev/pingcap-testing-account/dev",
			ScenarioHotfix: "us-docker.pkg.dev/pingcap-testing-account/hotfix",
		}
	}
	result := make(map[string]string, len(d.ScenarioRegistries))
	for key, value := range d.ScenarioRegistries {
		result[key] = value
	}
	return result
}

func ValidScenario(s string) bool { return s == ScenarioDev || s == ScenarioHotfix || s == ScenarioGSA }

func (d DevBuild) ValidateScenarioRegistries() error {
	seen := map[string]string{}
	for scenario, base := range d.ScenarioRegistries {
		if !ValidScenario(scenario) {
			return fmt.Errorf("devbuild.scenario_registries: unknown scenario %q", scenario)
		}
		if len(base) > 256 || !garBase.MatchString(base) {
			return fmt.Errorf("devbuild.scenario_registries[%s]: expected a GAR repository base", scenario)
		}
		if previous, ok := seen[base]; ok {
			return fmt.Errorf("devbuild.scenario_registries: %s and %s must use different repositories", previous, scenario)
		}
		seen[base] = scenario
	}
	return nil
}
