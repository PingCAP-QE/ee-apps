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

func validateBrowserCreate(p *devbuild.CreatePayload, options *devbuild.DevBuildProductCapability, legacyRepos, gatewayBuild bool) error {
	spec := p.Request
	scenario := derefString(spec.Scenario)
	if spec.Scenario != nil && scenario != config.ScenarioDev && !gatewayBuild {
		return devbuildFieldError("scenario", "This browser form currently supports development builds only.")
	}
	if p.Dryrun || spec.IsHotfix != nil || spec.IsPushGCR != nil || spec.GitHash != nil ||
		spec.BuildEnv != nil || spec.Features != nil || spec.TargetImg != nil ||
		spec.ProductBaseImg != nil || spec.ProductDockerfile != nil ||
		(spec.PipelineEngine != nil && *spec.PipelineEngine != tektonEngine) {
		return &devbuild.DevBuildBadRequestError{Code: http.StatusBadRequest, Message: "The browser request includes unsupported build options."}
	}

	if options == nil || options.DefaultRepository == nil {
		return devbuildFieldError("product", "Choose a supported product.")
	}
	if !slices.Contains(options.Platforms, spec.Platform) {
		return devbuildFieldError("platform", "Choose a platform supported by this product.")
	}
	repo := derefString(spec.GithubRepo)
	edition := normalizeEdition(spec.Edition)
	if edition == "" {
		edition = options.DefaultEdition
	}
	if legacyRepos && scenario != config.ScenarioGSA && repo != "" && slices.Contains(options.Editions, edition) && !repositoryListed(editionRepositories(options, edition), repo) {
		return devbuildFieldError("githubRepo", "Choose a repository supported by this product.")
	}
	if !validBrowserGitRef(spec.GitRef) {
		return devbuildFieldError("gitRef", "Enter a valid branch, tag, pull request number, or 40-character commit SHA.")
	}

	version := strings.TrimSpace(derefString(spec.Version))
	if utf8.RuneCountInString(version) > 128 || strings.ContainsFunc(version, unicode.IsControl) {
		return devbuildFieldError("version", "Use at most 128 characters with no control characters.")
	}
	if plugin := derefString(spec.PluginGitRef); plugin != "" {
		if !validBrowserGitRef(plugin) || !(strings.HasPrefix(plugin, "branch/") || strings.HasPrefix(plugin, "tag/")) {
			return devbuildFieldError("pluginGitRef", "Enter branch/<name> or tag/<name>.")
		}
	}
	if derefString(spec.BuilderImg) != "" {
		return devbuildFieldError("builderImg", "Use the default builder image for this product.")
	}
	spec.Version = &version
	spec.PipelineEngine = new(tektonEngine)
	return nil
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
