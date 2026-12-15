package config

import "testing"

func TestScenarioRegistryMapping(t *testing.T) {
	defaults := (DevBuild{}).EffectiveScenarioRegistries()
	if defaults[ScenarioDev] != "us-docker.pkg.dev/pingcap-testing-account/dev" || defaults[ScenarioHotfix] != "us-docker.pkg.dev/pingcap-testing-account/hotfix" || defaults[ScenarioGSA] != "" {
		t.Fatal(defaults)
	}
	for _, mapping := range []map[string]string{
		{"dev": "https://example.com"}, {"gsa": "us-docker.pkg.dev/project/security/path"}, {"release": "us-docker.pkg.dev/project/security"},
		{"dev": "us-docker.pkg.dev/project/shared", "gsa": "us-docker.pkg.dev/project/shared"},
	} {
		if err := (DevBuild{ScenarioRegistries: mapping}).ValidateScenarioRegistries(); err == nil {
			t.Fatalf("accepted invalid mapping: %v", mapping)
		}
	}
	cfg := DevBuild{ScenarioRegistries: map[string]string{"gsa": "us-docker.pkg.dev/project/security"}}
	if err := cfg.ValidateScenarioRegistries(); err != nil {
		t.Fatal(err)
	}
	resolved := cfg.EffectiveScenarioRegistries()
	if resolved[ScenarioDev] != "" {
		t.Fatal("explicit map must not silently fill a missing scenario")
	}
	resolved[ScenarioGSA] = "changed"
	if cfg.ScenarioRegistries[ScenarioGSA] == "changed" {
		t.Fatal("resolved map aliases reloadable config")
	}
}
