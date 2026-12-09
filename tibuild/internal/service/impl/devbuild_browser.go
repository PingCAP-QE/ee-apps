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

func (s *devbuildsrvc) productCapability(product string, browser *config.BrowserDevBuildCreate) *devbuild.DevBuildProductCapability {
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
	if browser == nil || !browser.Enabled {
		return out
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
	for _, candidate := range browser.Repositories[product] {
		candidate = strings.TrimSpace(candidate)
		if _, err := config.NewRepoAllowlist([]string{candidate}); err != nil || strings.Contains(candidate, "*") {
			continue
		}
		if !slices.Contains(out.Repositories, candidate) &&
			checkExplicitRepo(candidate, s.productRepoMap, product, s.currentAllowlist()) == nil {
			out.Repositories = append(out.Repositories, candidate)
		}
	}
	for _, image := range browser.BuilderImages[product] {
		// Browser users may choose only curated, immutable images. Keep the
		// existing repository policy in force for every configured choice.
		if !strings.Contains(image.Image, "@sha256:") ||
			validateBuilderImage(s.builderImageAllowlist, image.Image) != nil {
			continue
		}
		var platforms []string
		for _, platform := range image.Platforms {
			if slices.Contains(out.Platforms, platform) {
				platforms = append(platforms, platform)
			}
		}
		if len(platforms) > 0 {
			out.BuilderImages = append(out.BuilderImages, &devbuild.DevBuildBuilderImage{Image: image.Image, Platforms: platforms})
		}
	}
	return out
}

func (s *devbuildsrvc) validateBrowserCreate(p *devbuild.CreatePayload) error {
	browser := s.browserCreate.Load()
	if browser == nil || !browser.Enabled {
		return &devbuild.DevBuildForbiddenError{Code: http.StatusForbidden, Message: "Browser creation is disabled."}
	}
	spec := p.Request
	if p.Dryrun || spec.IsHotfix != nil || spec.IsPushGCR != nil || spec.GitHash != nil ||
		spec.BuildEnv != nil || spec.Features != nil || spec.TargetImg != nil ||
		spec.ProductBaseImg != nil || spec.ProductDockerfile != nil ||
		(spec.PipelineEngine != nil && *spec.PipelineEngine != tektonEngine) {
		return &devbuild.DevBuildBadRequestError{Code: http.StatusBadRequest, Message: "The browser request includes unsupported build options."}
	}

	options := s.productCapability(spec.Product, browser)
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
	if image := derefString(spec.BuilderImg); image != "" &&
		!slices.ContainsFunc(options.BuilderImages, func(option *devbuild.DevBuildBuilderImage) bool {
			return option.Image == image && slices.Contains(option.Platforms, spec.Platform)
		}) {
		return browserFieldError("builderImg", "Choose an approved builder image for this platform.")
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
