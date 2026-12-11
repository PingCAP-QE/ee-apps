package impl

import (
	"net/http"
	"slices"
	"strconv"
	"strings"
	"unicode"
	"unicode/utf8"

	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/devbuild"
)

func (s *devbuildsrvc) productCapability(product string) *devbuild.DevBuildProductCapability {
	repo, exists := s.productRepoMap[product]
	if !exists {
		return nil
	}
	capability, restricted := productBuildCapabilities[product]
	if !restricted {
		capability = productBuildCapability{Platforms: supportedPlatforms, Editions: []string{"community"}}
	}
	out := &devbuild.DevBuildProductCapability{
		ID: product, Label: productLabel(product), Editions: capability.Editions,
		Platforms: capability.Platforms, DefaultEdition: capability.Editions[0], DefaultPlatform: "linux",
	}
	switch product {
	case "pd":
		out.Editions = []string{"community", "nextgen"}
	case "tidb":
		out.Editions = []string{"community", "enterprise"}
		out.PluginEditions = []string{"enterprise"}
	}
	out.DefaultRepository = &repo
	out.Repositories = []string{repo}
	return out
}

func (s *devbuildsrvc) validateBrowserCreate(p *devbuild.CreatePayload) error {
	spec := p.Request
	if p.Dryrun || spec.IsHotfix != nil || spec.IsPushGCR != nil || spec.GitHash != nil ||
		spec.BuildEnv != nil || spec.Features != nil || spec.TargetImg != nil ||
		spec.ProductBaseImg != nil || spec.ProductDockerfile != nil ||
		(spec.PipelineEngine != nil && *spec.PipelineEngine != tektonEngine) {
		return &devbuild.DevBuildBadRequestError{Code: http.StatusBadRequest, Message: "The browser request includes unsupported build options."}
	}

	options := s.productCapability(spec.Product)
	if options == nil {
		return browserFieldError("product", "Choose a supported product.")
	}
	if !slices.Contains(options.Editions, spec.Edition) {
		return browserFieldError("edition", "Choose an edition supported by this product.")
	}
	if !slices.Contains(options.Platforms, spec.Platform) {
		return browserFieldError("platform", "Choose a platform supported by this product.")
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
