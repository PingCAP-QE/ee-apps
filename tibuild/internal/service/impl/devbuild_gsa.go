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
)

var gsaTiDBFork = regexp.MustCompile(`^pingcap/tidb-ghsa(-[a-z0-9]{4}){3}$`)

// The name identifies the initial supported product; it is not authorization.
// Broker registration, live fork/advisory access and expiry authorize each read.
func (cfg devbuildProducts) resolveGSABuildTarget(request *devbuild.DevBuildSpec) (string, string, error) {
	repo := derefString(request.GithubRepo)
	if request.Product != "tidb" || !gsaTiDBFork.MatchString(repo) {
		return "", "", repositoryDenied(repo)
	}
	if request.Platform != LinuxAmd64 || (request.Edition != "" && normalizeEdition(request.Edition) != "community") ||
		derefString(request.PluginGitRef) != "" || derefString(request.BuilderImg) != "" {
		return "", "", devbuildFieldError("scenario", "GSA currently supports TiDB community on linux/amd64 with the default builder.")
	}
	if !(strings.HasPrefix(request.GitRef, "branch/") || strings.HasPrefix(request.GitRef, "pull/") || strings.HasPrefix(request.GitRef, "commit/") || isHex(request.GitRef)) {
		return "", "", devbuildFieldError("gitRef", "Choose a branch, pull request or commit for GSA.")
	}
	// Keep current product/edition/platform validation against the upstream entry.
	upstream := *request
	upstream.Scenario = nil
	upstream.GithubRepo = nil
	base, edition, err := cfg.resolveBuildTarget(&upstream)
	if err != nil {
		return "", "", err
	}
	if base != "pingcap/tidb" || edition != "community" {
		return "", "", repositoryDenied(repo)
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
