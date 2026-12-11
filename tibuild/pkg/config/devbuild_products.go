package config

import (
	_ "embed"
	"fmt"
	"slices"
	"strings"

	"gopkg.in/yaml.v3"
)

// DevBuildEdition describes one edition supported by a DevBuild product.
type DevBuildEdition struct {
	ID           string   `yaml:"id" json:"id"`
	Label        string   `yaml:"label" json:"label"`
	Platforms    []string `yaml:"platforms,omitempty" json:"platforms,omitempty"`
	Repositories []string `yaml:"repositories,omitempty" json:"repositories,omitempty"`
	PluginGitRef bool     `yaml:"plugin_git_ref,omitempty" json:"plugin_git_ref,omitempty"`
}

type DevBuildProduct struct {
	Repo     string            `yaml:"repo" json:"repo"`
	Editions []DevBuildEdition `yaml:"editions,omitempty" json:"editions,omitempty"`
}

// DevBuildEditionIDs lists the edition values accepted by the DevBuild API.
func DevBuildEditionIDs() []string {
	return []string{"enterprise", "community", "fips", "failpoint", "experiment", "nextgen", "next-gen", "enterprise-without-plugins"}
}

// DevBuildPlatforms lists the standard targets and OS groups in the catalogue.
func DevBuildPlatforms() []string {
	return []string{"linux", "linux/amd64", "linux/arm64", "darwin", "darwin/amd64", "darwin/arm64"}
}

//go:embed devbuild_editions.yaml
var editionsYAML []byte

var defaultBuildEditions = func() map[string][]DevBuildEdition {
	var defaults map[string][]DevBuildEdition
	if err := yaml.Unmarshal(editionsYAML, &defaults); err != nil {
		panic(fmt.Errorf("parse built-in devbuild editions: %w", err))
	}
	for product, editions := range defaults {
		if err := validateEditions(product, editions); err != nil {
			panic(fmt.Errorf("invalid built-in devbuild editions: %w", err))
		}
	}
	if len(defaults["*"]) == 0 {
		panic("missing fallback devbuild editions")
	}
	return defaults
}()

// EditionsForProduct returns the configured list, falling back to the built-in
// artifact profiles when a deployment only configures the repository.
func (d DevBuild) EditionsForProduct(product string) []DevBuildEdition {
	if options := d.Products[product].Editions; options != nil {
		return options
	}
	if editions, ok := defaultBuildEditions[product]; ok {
		return editions
	}
	return defaultBuildEditions["*"]
}

// EffectiveDevBuild resolves the legacy top-level keys for existing deployments.
// An explicitly configured nested map takes precedence as a whole.
func (s *Service) EffectiveDevBuild() DevBuild {
	d := s.DevBuild
	if d.Products == nil {
		d.Products = make(map[string]DevBuildProduct, len(s.ProductRepoMap))
		for id, repo := range s.ProductRepoMap {
			d.Products[id] = DevBuildProduct{Repo: repo}
		}
	}
	if d.ImageMirrorURLMap == nil {
		d.ImageMirrorURLMap = s.ImageMirrorURLMap
	}
	return d
}

func validateEditions(product string, options []DevBuildEdition) error {
	editions, platforms := DevBuildEditionIDs(), DevBuildPlatforms()
	path := fmt.Sprintf("devbuild.products[%q].editions", product)
	if len(options) == 0 {
		return fmt.Errorf("%s: expected at least one edition", path)
	}
	seen := make(map[string]bool, len(options))
	for _, option := range options {
		// Keep the API alias next-gen at the request boundary; the catalogue
		// publishes a single canonical ID for it.
		if !slices.Contains(editions, option.ID) || option.ID == "next-gen" || seen[option.ID] {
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
		for _, repo := range option.Repositories {
			if !validBuildRepo(repo) {
				return fmt.Errorf("%s: edition %q requires repository in <owner>/<repo> form", path, option.ID)
			}
		}
	}
	return nil
}

func validBuildRepo(repo string) bool {
	owner, name, found := strings.Cut(repo, "/")
	return found && owner != "" && name != "" && !strings.ContainsAny(repo, "* \t\r\n") && !strings.Contains(name, "/")
}
