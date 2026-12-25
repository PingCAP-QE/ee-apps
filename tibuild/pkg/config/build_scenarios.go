package config

const (
	ScenarioDev     = "dev"
	ScenarioHotfix  = "hotfix"
	ScenarioRefresh = "refresh"
	ScenarioGSA     = "gsa"
)

func ValidScenario(s string) bool {
	return s == ScenarioDev || s == ScenarioHotfix || s == ScenarioGSA || s == ScenarioRefresh
}
