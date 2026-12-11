package impl

import (
	"fmt"
	"net/http"
	"slices"
	"strings"

	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/devbuild"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/config"
)

// devbuildProducts keeps build capabilities and repository defaults in one
// read-only snapshot so a request sees a consistent config during reload.
type devbuildProducts struct {
	repos  map[string]string
	policy config.DevBuild
}

func (s *devbuildsrvc) configureProducts(cfg *config.Service) {
	policy := cfg.EffectiveDevBuild()
	repos := make(map[string]string, len(policy.Products))
	for id, product := range policy.Products {
		repos[id] = product.Repo
	}
	s.products.Store(&devbuildProducts{repos: repos, policy: policy})
}

func (s *devbuildsrvc) currentProducts() devbuildProducts {
	if products := s.products.Load(); products != nil {
		return *products
	}
	return devbuildProducts{}
}

func (cfg devbuildProducts) capability(product string) *devbuild.DevBuildProductCapability {
	repo := cfg.repos[product]
	restrictions, restricted := productBuildCapabilities[product]
	basePlatforms := supportedPlatforms
	if restricted {
		basePlatforms = restrictions.Platforms
	}
	out := &devbuild.DevBuildProductCapability{
		ID: product, Label: productLabel(product), Platforms: basePlatforms,
		EditionLabels: make(map[string]string), EditionPlatforms: make(map[string][]string),
		EditionRepositories: make(map[string][]string),
	}
	if repo != "" {
		out.Repositories = []string{repo}
		out.DefaultRepository = &repo
	}
	for _, edition := range cfg.policy.EditionsForProduct(product) {
		if restricted && !slices.Contains(restrictions.Editions, edition.ID) {
			continue
		}
		if len(edition.Platforms) > 0 {
			var allowed []string
			for _, platform := range edition.Platforms {
				if slices.Contains(basePlatforms, platform) {
					allowed = append(allowed, platform)
				}
			}
			if len(allowed) == 0 {
				continue
			}
			out.EditionPlatforms[edition.ID] = allowed
		}
		out.Editions = append(out.Editions, edition.ID)
		out.EditionLabels[edition.ID] = edition.Label
		if len(edition.Repositories) > 0 {
			out.EditionRepositories[edition.ID] = edition.Repositories
		}
		if edition.PluginGitRef && (!restricted || restrictions.SupportsPlugin) {
			out.PluginEditions = append(out.PluginEditions, edition.ID)
		}
	}
	if len(out.Editions) == 0 {
		return nil
	}
	out.DefaultEdition = defaultEdition(out, repo)
	out.DefaultPlatform = basePlatforms[0]
	if platforms := out.EditionPlatforms[out.DefaultEdition]; len(platforms) > 0 && !slices.Contains(platforms, out.DefaultPlatform) {
		out.DefaultPlatform = platforms[0]
	}
	return out
}

type productBuildCapability struct {
	Label           string
	Platforms       []string
	Editions        []string
	PipelineEngines []string
	SupportsHotfix  bool
	SupportsPlugin  bool
}

// Entries declare constraints for products whose build support is restricted.
// These restrictions apply in addition to the configured edition catalogue.
var productBuildCapabilities = map[string]productBuildCapability{
	"tidb-cse":           {Label: "TiDB Serverless", Platforms: []string{"linux", LinuxAmd64, LinuxArm64}, Editions: []string{"community"}, PipelineEngines: []string{tektonEngine}},
	"pd-cse":             {Label: "PD Serverless", Platforms: []string{"linux", LinuxAmd64, LinuxArm64}, Editions: []string{"community"}, PipelineEngines: []string{tektonEngine}},
	"tidb-operator-cse":  {Label: "TiDB Operator Serverless", Platforms: []string{"linux", LinuxAmd64, LinuxArm64}, Editions: []string{"community"}, PipelineEngines: []string{tektonEngine}},
	"cassandra-on-mysql": {Label: "Cassandra on MySQL", Platforms: []string{"linux", LinuxAmd64, LinuxArm64}, Editions: []string{"community"}, PipelineEngines: []string{tektonEngine}},
	"qdrant-on-tidb":     {Label: "Qdrant on TiDB", Platforms: []string{"linux", LinuxAmd64, LinuxArm64}, Editions: []string{"community"}, PipelineEngines: []string{tektonEngine}},
}

func validateProductRequest(request *devbuild.DevBuildSpec) error {
	capability, ok := productBuildCapabilities[request.Product]
	if !ok {
		return nil
	}
	badRequest := func(message string) error {
		return &devbuild.DevBuildBadRequestError{Code: http.StatusBadRequest, Message: fmt.Sprintf("product %q: %s", request.Product, message)}
	}
	if request.Platform != "" && !slices.Contains(capability.Platforms, request.Platform) {
		return badRequest(fmt.Sprintf("supported platforms are %v", capability.Platforms))
	}
	if engine := derefString(request.PipelineEngine); engine != "" && !slices.Contains(capability.PipelineEngines, engine) {
		return badRequest(fmt.Sprintf("supported engines are %v", capability.PipelineEngines))
	}
	if request.IsHotfix != nil && *request.IsHotfix && !capability.SupportsHotfix {
		return badRequest("hotfix builds are unsupported")
	}
	if derefString(request.PluginGitRef) != "" && !capability.SupportsPlugin {
		return badRequest("enterprise plugins are unsupported")
	}
	return nil
}

func devbuildFieldError(field, message string) error {
	return &devbuild.DevBuildBadRequestError{Code: http.StatusBadRequest, Message: message, Field: &field}
}

func editionSupportsRepo(options *devbuild.DevBuildProductCapability, edition, repo string) bool {
	repos := options.EditionRepositories[edition]
	return len(repos) == 0 || slices.ContainsFunc(repos, func(candidate string) bool {
		return strings.EqualFold(candidate, repo)
	})
}

func defaultEdition(options *devbuild.DevBuildProductCapability, repo string) string {
	for _, edition := range options.Editions {
		if editionSupportsRepo(options, edition, repo) {
			return edition
		}
	}
	return ""
}

func validateBuildEdition(options *devbuild.DevBuildProductCapability, request *devbuild.DevBuildSpec, repo string) (string, error) {
	if options == nil {
		return "", devbuildFieldError("edition", "No editions are configured for this product.")
	}
	edition := normalizeEdition(request.Edition)
	if edition == "" {
		edition = defaultEdition(options, repo)
		if edition == "" {
			return "", devbuildFieldError("edition", fmt.Sprintf("No editions are supported for repository %s.", repo))
		}
	}
	if !slices.Contains(options.Editions, edition) {
		return "", devbuildFieldError("edition", fmt.Sprintf("Edition %q is not supported for %s. Supported editions are %s.",
			edition, request.Product, strings.Join(options.Editions, ", ")))
	}
	if !editionSupportsRepo(options, edition, repo) {
		return "", devbuildFieldError("edition", fmt.Sprintf("Edition %q is not supported for repository %s.", edition, repo))
	}
	if derefString(request.PluginGitRef) != "" && !slices.Contains(options.PluginEditions, edition) {
		return "", devbuildFieldError("pluginGitRef", fmt.Sprintf("Edition %q does not support an enterprise plugin ref.", edition))
	}
	platform := request.Platform
	if platform == "" {
		platform = "linux"
	}
	if allowed := options.EditionPlatforms[edition]; len(allowed) > 0 && !slices.Contains(allowed, platform) {
		return "", devbuildFieldError("platform", fmt.Sprintf("Edition %q supports platforms %s.", edition, strings.Join(allowed, ", ")))
	}
	return edition, nil
}
