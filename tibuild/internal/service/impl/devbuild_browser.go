package impl

import (
	"net/http"
	"slices"
	"strconv"
	"strings"
	"unicode"
	"unicode/utf8"

	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/devbuild"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/config"
)

// devbuildProducts keeps browser options and repository defaults in one
// read-only snapshot so a request sees a consistent config during reload.
type devbuildProducts struct {
	repos  map[string]string
	policy config.DevBuild
}

func (s *devbuildsrvc) configureProducts(cfg *config.Service) {
	s.products.Store(&devbuildProducts{repos: cfg.ProductRepoMap, policy: cfg.DevBuild})
}

func (s *devbuildsrvc) currentProducts() devbuildProducts {
	if products := s.products.Load(); products != nil {
		return *products
	}
	return devbuildProducts{}
}

func (cfg devbuildProducts) capability(product string) *devbuild.DevBuildProductCapability {
	repo, exists := cfg.repos[product]
	if !exists {
		return nil
	}
	restrictions, restricted := productBuildCapabilities[product]
	basePlatforms := supportedPlatforms
	if restricted {
		basePlatforms = restrictions.Platforms
	}
	out := &devbuild.DevBuildProductCapability{
		ID: product, Label: productLabel(product), Platforms: basePlatforms,
		Repositories: []string{repo}, DefaultRepository: &repo,
		EditionLabels: make(map[string]string), EditionPlatforms: make(map[string][]string),
	}
	for _, edition := range cfg.policy.EditionsForBrowser(product) {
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

func validateBrowserCreate(p *devbuild.CreatePayload, options *devbuild.DevBuildProductCapability) error {
	spec := p.Request
	if p.Dryrun || spec.IsHotfix != nil || spec.IsPushGCR != nil || spec.GitHash != nil ||
		spec.BuildEnv != nil || spec.Features != nil || spec.TargetImg != nil ||
		spec.ProductBaseImg != nil || spec.ProductDockerfile != nil ||
		(spec.PipelineEngine != nil && *spec.PipelineEngine != tektonEngine) {
		return &devbuild.DevBuildBadRequestError{Code: http.StatusBadRequest, Message: "The browser request includes unsupported build options."}
	}

	if options == nil {
		return browserFieldError("product", "Choose a supported product.")
	}
	if !slices.Contains(options.Editions, spec.Edition) {
		return browserFieldError("edition", "Choose an edition supported by this product.")
	}
	if !slices.Contains(options.Platforms, spec.Platform) {
		return browserFieldError("platform", "Choose a platform supported by this product.")
	}
	if platforms, restricted := options.EditionPlatforms[spec.Edition]; restricted && !slices.Contains(platforms, spec.Platform) {
		return browserFieldError("platform", "Choose a platform supported by this edition.")
	}
	repo := derefString(spec.GithubRepo)
	if repo != "" && !slices.Contains(options.Repositories, repo) {
		return browserFieldError("githubRepo", "Choose a repository supported by this product.")
	}
	if !validBrowserGitRef(spec.GitRef) {
		return browserFieldError("gitRef", "Enter a valid branch, tag, pull request number, or 40-character commit SHA.")
	}

	version := strings.TrimSpace(derefString(spec.Version))
	if utf8.RuneCountInString(version) > 128 || strings.ContainsFunc(version, unicode.IsControl) {
		return browserFieldError("version", "Use at most 128 characters with no control characters.")
	}
	if plugin := derefString(spec.PluginGitRef); plugin != "" {
		if !slices.Contains(options.PluginEditions, spec.Edition) || !validBrowserGitRef(plugin) ||
			!(strings.HasPrefix(plugin, "branch/") || strings.HasPrefix(plugin, "tag/")) {
			return browserFieldError("pluginGitRef", "Enter branch/<name> or tag/<name> for a supported enterprise edition.")
		}
	}
	if derefString(spec.BuilderImg) != "" {
		return browserFieldError("builderImg", "Use the default builder image for this product.")
	}
	spec.Version = &version
	spec.PipelineEngine = new(tektonEngine)
	return nil
}

func browserFieldError(field, message string) error {
	return &devbuild.DevBuildBadRequestError{Code: http.StatusBadRequest, Message: message, Field: &field}
}

func validBrowserGitRef(ref string) bool {
	if utf8.RuneCountInString(ref) > 128 || !validGitRef(ref) {
		return false
	}
	kind, value, _ := strings.Cut(ref, "/")
	switch kind {
	case "pull":
		number, err := strconv.ParseUint(value, 10, 53)
		return err == nil && number > 0
	case "branch", "tag":
		if value == "@" || strings.HasPrefix(value, "-") || strings.HasSuffix(value, ".") ||
			strings.Contains(value, "..") || strings.Contains(value, "@{") ||
			strings.ContainsAny(value, "~^:?*[\\") || strings.ContainsFunc(value, func(r rune) bool {
			return unicode.IsControl(r) || unicode.IsSpace(r)
		}) {
			return false
		}
		for _, part := range strings.Split(value, "/") {
			if part == "" || strings.HasPrefix(part, ".") || strings.HasSuffix(part, ".lock") {
				return false
			}
		}
	}
	return true
}
