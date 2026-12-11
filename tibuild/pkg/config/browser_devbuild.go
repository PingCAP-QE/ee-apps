package config

import (
	_ "embed"
	"fmt"
	"slices"
	"strings"

	"gopkg.in/yaml.v3"
)

// BrowserEdition describes one choice in the browser DevBuild form.
type BrowserEdition struct {
	ID           string   `yaml:"id" json:"id"`
	Label        string   `yaml:"label" json:"label"`
	Platforms    []string `yaml:"platforms,omitempty" json:"platforms,omitempty"`
	PluginGitRef bool     `yaml:"plugin_git_ref,omitempty" json:"plugin_git_ref,omitempty"`
}

// DevBuildEditionIDs lists the edition values accepted by the DevBuild API.
func DevBuildEditionIDs() []string {
	return []string{"enterprise", "community", "fips", "failpoint", "experiment", "nextgen", "next-gen", "enterprise-without-plugins"}
}

// BrowserBuildPlatforms lists the platform choices the browser form supports.
func BrowserBuildPlatforms() []string {
	return []string{"linux", "linux/amd64", "linux/arm64", "darwin", "darwin/amd64", "darwin/arm64"}
}

//go:embed browser_devbuild.yaml
var browserDefaultsYAML []byte

var defaultBrowserEditions = func() map[string][]BrowserEdition {
	var defaults map[string][]BrowserEdition
	if err := yaml.Unmarshal(browserDefaultsYAML, &defaults); err != nil {
		panic(fmt.Errorf("parse built-in browser editions: %w", err))
	}
	if err := validateBrowserEditions(defaults); err != nil {
		panic(fmt.Errorf("invalid built-in browser editions: %w", err))
	}
	if len(defaults["*"]) == 0 {
		panic("missing fallback browser editions")
	}
	return defaults
}()

// EditionsForBrowser returns the ordered choices for a product. A deployment
// entry replaces the whole list for that product. The first choice is the default.
func (d DevBuild) EditionsForBrowser(product string) []BrowserEdition {
	if editions, ok := d.BrowserEditions[product]; ok {
		return editions
	}
	if editions, ok := defaultBrowserEditions[product]; ok {
		return editions
	}
	if editions, ok := d.BrowserEditions["*"]; ok {
		return editions
	}
	return defaultBrowserEditions["*"]
}

func validateBrowserEditions(products map[string][]BrowserEdition) error {
	editions, platforms := DevBuildEditionIDs(), BrowserBuildPlatforms()
	for product, options := range products {
		path := fmt.Sprintf("devbuild.browser_editions[%q]", product)
		if product == "" || strings.TrimSpace(product) != product || len(options) == 0 {
			return fmt.Errorf("%s: expected a product name and at least one edition", path)
		}
		seen := make(map[string]bool, len(options))
		for _, option := range options {
			if !slices.Contains(editions, option.ID) || seen[option.ID] {
				return fmt.Errorf("%s: unknown or duplicate edition %q", path, option.ID)
			}
			seen[option.ID] = true
			if strings.TrimSpace(option.Label) == "" {
				return fmt.Errorf("%s: edition %q requires a label", path, option.ID)
			}
			for _, platform := range option.Platforms {
				if !slices.Contains(platforms, platform) {
					return fmt.Errorf("%s: edition %q has unsupported platform %q", path, option.ID, platform)
				}
			}
		}
	}
	return nil
}
