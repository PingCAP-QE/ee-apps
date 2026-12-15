package buildplan

import (
	"encoding/json"
	"errors"
	"os"
	"regexp"
)

// Policy is operator configuration, separate from caller-controlled build inputs.
type Policy struct {
	ScenarioRegistries map[string]string `json:"scenario_registries"`
}

var registryBase = regexp.MustCompile(`^[a-z0-9-]+-docker\.pkg\.dev/[a-z0-9][a-z0-9-]*/[a-z0-9][a-z0-9._-]*$`)

func (p Policy) Validate() error {
	seen := map[string]bool{}
	for scenario, base := range p.ScenarioRegistries {
		if (scenario != "dev" && scenario != "hotfix" && scenario != "gsa") || len(base) > 256 || !registryBase.MatchString(base) || seen[base] {
			return errors.New("invalid_build_scenario_policy")
		}
		seen[base] = true
	}
	if p.ScenarioRegistries["gsa"] == "" {
		return errors.New("gsa_registry_not_configured")
	}
	return nil
}

func LoadPolicy(path string) (Policy, error) {
	var policy Policy
	data, err := os.ReadFile(path)
	if err != nil {
		return policy, errors.New("build_policy_unavailable")
	}
	if err := json.Unmarshal(data, &policy); err != nil {
		return policy, errors.New("invalid_build_scenario_policy")
	}
	return policy, policy.Validate()
}
