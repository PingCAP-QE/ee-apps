package impl

import (
	"net/http"
	"regexp"
	"strings"
	"time"

	"github.com/PingCAP-QE/ee-apps/github-token-broker/client/githubauth"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/devbuild"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/config"
	"github.com/google/go-github/v93/github"
	"golang.org/x/mod/semver"
)

var gsaFork = regexp.MustCompile(`(?i)^([a-z0-9_.-]+/[a-z0-9_.-]+)-ghsa(-[a-z0-9]{4}){3}$`)

func validateGSAVersion(version string) error {
	if version == "" {
		return nil
	}
	// Match artifacts' assert_version limit so accepted requests cannot fail
	// later in the image generator. This is not the 128-character OCI limit.
	if len(version) > 64 || !semver.IsValid(version) {
		return devbuildFieldError("version", "GSA version must be a SemVer of at most 64 characters, for example v8.5.6-20261216-b0ff608.")
	}
	return nil
}

// Resolve the upstream through the same configured product/edition/platform
// policy as dev and hotfix. The fork name is only a routing convention;
// broker registration and live advisory/fork checks authorize actual access.
func (cfg devbuildProducts) resolveGSABuildTarget(request *devbuild.DevBuildSpec) (string, string, error) {
	if !strings.HasPrefix(request.GitRef, "pull/") || !validGitRef(request.GitRef) {
		return "", "", devbuildFieldError("gitRef", "GSA builds require pull/<positive PR number>.")
	}
	repo := derefString(request.GithubRepo)
	match := gsaFork.FindStringSubmatch(repo)
	if match == nil {
		return "", "", repositoryDenied(repo)
	}
	upstream := *request
	upstream.Scenario = nil
	upstream.GithubRepo = &match[1]
	// Legacy deployments authorize their configured implicit default even when
	// they do not configure an explicit-repository allowlist.
	if product, ok := cfg.policy.Products[request.Product]; ok && product.Repositories == nil && match[1] == product.Repo {
		upstream.GithubRepo = nil
	}
	_, edition, err := cfg.resolveBuildTarget(&upstream)
	if err != nil {
		return "", "", err
	}
	return repo, edition, nil
}

// A GSA metadata read is pinned to the requested fork and contents:read. Its
// credential comes exclusively from the broker, without the ordinary client's
// compatibility PAT. The broker client already disables caching for source=gsa.
func newGSASourceClientFactory(cfg config.Github) func(string) (*github.Client, error) {
	brokerURL, tokenFile := cfg.BrokerURL, cfg.BrokerTokenFile
	return func(repo string) (*github.Client, error) {
		if brokerURL == "" {
			return nil, &devbuild.DevBuildInternalServerError{Code: http.StatusServiceUnavailable, Message: "GSA credential broker is not configured."}
		}
		return github.NewClient(github.WithHTTPClient(&http.Client{Timeout: 30 * time.Second, Transport: githubauth.NewTransport(githubauth.Config{
			BrokerURL: brokerURL, TokenFile: tokenFile, Repo: repo, Permissions: map[string]string{"contents": "read"},
		})}))
	}
}

func (s *devbuildsrvc) buildSourceClient(scenario, repo string) (*github.Client, error) {
	if scenario != config.ScenarioGSA {
		return s.ghClient, nil
	}
	if s.gsaSourceClient == nil {
		return nil, &devbuild.DevBuildInternalServerError{Code: http.StatusServiceUnavailable, Message: "GSA credential broker is not configured."}
	}
	return s.gsaSourceClient(repo)
}
