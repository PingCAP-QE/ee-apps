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
	policy          config.DevBuild
	legacyAllowlist config.RepoAllowlist
	legacyUnknown   bool
}

func (s *devbuildsrvc) configureProducts(cfg *config.Service) error {
	policy := cfg.EffectiveDevBuild()
	allowlist, err := config.NewRepoAllowlist(policy.GithubRepoAllowlist)
	if err != nil {
		return err
	}
	legacyUnknown := cfg.DevBuild.Products == nil
	for _, product := range policy.Products {
		legacyUnknown = legacyUnknown || product.Repositories == nil
	}
	s.products.Store(&devbuildProducts{policy: policy, legacyAllowlist: allowlist, legacyUnknown: legacyUnknown})
	return nil
}

func (s *devbuildsrvc) currentProducts() devbuildProducts {
	if products := s.products.Load(); products != nil {
		return *products
	}
	return devbuildProducts{}
}

func (cfg devbuildProducts) capability(product string) *devbuild.DevBuildProductCapability {
	definition := cfg.policy.Products[product]
	repos := definition.SourceRepositories()
	restrictions, restricted := productBuildCapabilities[product]
	basePlatforms := supportedPlatforms
	if restricted {
		basePlatforms = restrictions.Platforms
	}
	out := &devbuild.DevBuildProductCapability{
		ID: product, Label: productLabel(product), Platforms: basePlatforms, Repositories: repos,
		EditionLabels: make(map[string]string), EditionPlatforms: make(map[string][]string),
		EditionRepositories: make(map[string][]string),
	}
	if len(repos) > 0 {
		out.DefaultRepository = &repos[0]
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
		if len(edition.Repositories) > 0 {
			editionRepos := edition.Repositories
			// An explicit scoped edition list is authoritative. Built-in
			// catalogues describe support only and cannot grant repository access.
			if definition.Repositories == nil || definition.Editions == nil {
				editionRepos = slices.DeleteFunc(slices.Clone(editionRepos), func(repo string) bool {
					return !cfg.productAllowsRepository(definition, repo)
				})
			}
			if len(editionRepos) == 0 {
				continue
			}
			out.EditionRepositories[edition.ID] = editionRepos
		}
		out.Editions = append(out.Editions, edition.ID)
		out.EditionLabels[edition.ID] = edition.Label
		if edition.PluginGitRef && (!restricted || restrictions.SupportsPlugin) {
			out.PluginEditions = append(out.PluginEditions, edition.ID)
		}
	}
	if len(out.Editions) == 0 {
		return nil
	}
	out.DefaultEdition = out.Editions[0]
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
	if (derefString(request.Scenario) == config.ScenarioHotfix || (request.IsHotfix != nil && *request.IsHotfix)) && !capability.SupportsHotfix {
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

func repositoryListed(repos []string, repo string) bool {
	return slices.ContainsFunc(repos, func(candidate string) bool {
		return strings.EqualFold(candidate, repo)
	})
}

func editionRepositories(options *devbuild.DevBuildProductCapability, edition string) []string {
	if repos := options.EditionRepositories[edition]; len(repos) > 0 {
		return repos
	}
	return options.Repositories
}

func (cfg devbuildProducts) productAllowsRepository(product config.DevBuildProduct, repo string) bool {
	if product.Repositories == nil && !cfg.legacyAllowlist.Empty() {
		return cfg.legacyAllowlist.Allows(repo)
	}
	return repositoryListed(product.SourceRepositories(), repo)
}

func (cfg devbuildProducts) resolveBuildTarget(request *devbuild.DevBuildSpec) (repo, edition string, err error) {
	if request.Scenario != nil && *request.Scenario == config.ScenarioGSA {
		return cfg.resolveGSABuildTarget(request)
	}
	product, known := cfg.policy.Products[request.Product]
	explicitRepo := derefString(request.GithubRepo)
	if !known && (!cfg.legacyUnknown || explicitRepo == "") {
		return "", "", devbuildFieldError("product", "unknown product or githubRepo")
	}
	options := cfg.capability(request.Product)
	if options == nil {
		return "", "", devbuildFieldError("edition", "No editions are configured for this product.")
	}
	edition = normalizeEdition(request.Edition)
	if edition == "" {
		edition = options.DefaultEdition
	}
	if !slices.Contains(options.Editions, edition) {
		return "", "", devbuildFieldError("edition", fmt.Sprintf("Edition %q is not supported for %s. Supported editions are %s.",
			edition, request.Product, strings.Join(options.Editions, ", ")))
	}
	repos := editionRepositories(options, edition)
	repo = explicitRepo
	if repo == "" && len(repos) > 0 {
		repo = repos[0]
	}
	if repo == "" {
		return "", "", devbuildFieldError("githubRepo", "unknown product or githubRepo")
	}
	if owner, name, found := strings.Cut(repo, "/"); !found || owner == "" || name == "" || strings.Contains(name, "/") {
		return "", "", devbuildFieldError("githubRepo", "githubRepo must be in the form <owner>/<repo>")
	}
	if product.Repositories != nil {
		if !repositoryListed(repos, repo) {
			return "", "", repositoryDenied(repo)
		}
	} else {
		legacyImplicitDefault := explicitRepo == "" && repo == product.Repo
		if !legacyImplicitDefault && !cfg.productAllowsRepository(product, repo) {
			return "", "", repositoryDenied(repo)
		}
		if restricted := options.EditionRepositories[edition]; len(restricted) > 0 && !repositoryListed(restricted, repo) {
			return "", "", devbuildFieldError("edition", fmt.Sprintf("Edition %q is not supported for repository %s.", edition, repo))
		}
	}
	if derefString(request.PluginGitRef) != "" && !slices.Contains(options.PluginEditions, edition) {
		return "", "", devbuildFieldError("pluginGitRef", fmt.Sprintf("Edition %q does not support an enterprise plugin ref.", edition))
	}
	platform := request.Platform
	if platform == "" {
		platform = "linux"
	}
	if allowed := options.EditionPlatforms[edition]; len(allowed) > 0 && !slices.Contains(allowed, platform) {
		return "", "", devbuildFieldError("platform", fmt.Sprintf("Edition %q supports platforms %s.", edition, strings.Join(allowed, ", ")))
	}
	return repo, edition, nil
}
