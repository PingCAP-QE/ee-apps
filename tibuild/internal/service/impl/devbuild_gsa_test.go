package impl

import (
	"encoding/json"
	"fmt"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/config"
	"github.com/google/go-github/v93/github"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent"
	entdevbuild "github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent/devbuild"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/devbuild"
	"github.com/stretchr/testify/require"
)

const gsaTestFork = "pingcap/tidb-ghsa-aaaa-bbbb-cccc"

func TestValidateGSAVersion(t *testing.T) {
	maxLengthVersion := "v1.2.3-" + strings.Repeat("a", 57)
	for _, tc := range []struct {
		name    string
		version string
		wantErr bool
	}{
		{name: "empty falls back to Git", version: ""},
		{name: "hotfix format", version: "v8.5.6-20261216-b0ff608"},
		{name: "exactly 64 characters", version: maxLengthVersion},
		{name: "missing v prefix", version: "8.5.6-20261216-b0ff608", wantErr: true},
		{name: "invalid prerelease", version: "v1.2.3-01", wantErr: true},
		{name: "over 64 characters", version: maxLengthVersion + "a", wantErr: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			err := validateGSAVersion(tc.version)
			if !tc.wantErr {
				require.NoError(t, err)
				return
			}
			var badRequest *devbuild.DevBuildBadRequestError
			require.ErrorAs(t, err, &badRequest)
			require.Equal(t, "version", *badRequest.Field)
		})
	}
}

func TestGSASyntheticEventIncludesRequestedVersion(t *testing.T) {
	const version = "v8.5.6-20261216-b0ff608"
	s := &devbuildsrvc{}
	record := &ent.DevBuild{
		ID: 42, Product: "tidb", Scenario: new(entdevbuild.ScenarioGsa),
		GithubRepo: gsaTestFork, GitRef: "pull/1", GitHash: allowlistTestSHA, Version: version,
	}
	event, err := s.newDevBuildCloudEvent(record, LinuxAmd64, gitRefInfo{BaseRef: "release-8.5", SHA: allowlistTestSHA})
	require.NoError(t, err)
	var body map[string]any
	require.NoError(t, json.Unmarshal(event.Data(), &body))
	require.Equal(t, map[string]any{"scenario": "gsa", "version": version}, body["tibuild"])

	record.Scenario = new(entdevbuild.ScenarioDev)
	record.GitRef = "branch/master"
	event, err = s.newDevBuildCloudEvent(record, LinuxAmd64, gitRefInfo{Ref: "refs/heads/master", SHA: allowlistTestSHA})
	require.NoError(t, err)
	body = nil
	require.NoError(t, json.Unmarshal(event.Data(), &body))
	require.Equal(t, map[string]any{"scenario": "dev"}, body["tibuild"])
}

func TestGSASyntheticEventsUseExistingSourceFields(t *testing.T) {
	s := &devbuildsrvc{}
	record := &ent.DevBuild{ID: 42, Product: "tidb", Scenario: new(entdevbuild.ScenarioGsa), GithubRepo: gsaTestFork, GitRef: "pull/1", GitHash: allowlistTestSHA}
	event, err := s.newDevBuildCloudEvent(record, LinuxAmd64, gitRefInfo{BaseRef: "release-8.5", SHA: allowlistTestSHA})
	require.NoError(t, err)
	require.Equal(t, ceTypeFakeGHPrDevBuild, event.Type())
	var body map[string]any
	require.NoError(t, json.Unmarshal(event.Data(), &body))
	require.Equal(t, map[string]any{"scenario": "gsa"}, body["tibuild"])
	require.Equal(t, gsaTestFork, body["repository"].(map[string]any)["full_name"])
	require.Equal(t, allowlistTestSHA, body["pull_request"].(map[string]any)["head"].(map[string]any)["sha"])
	require.Equal(t, allowlistTestSHA, event.Extensions()["paramgitrevision"])
	for _, ref := range []string{"branch/release-8.5", "tag/v8.5.6", "commit/" + allowlistTestSHA} {
		record.GitRef = ref
		_, err := s.newDevBuildCloudEvent(record, LinuxAmd64, gitRefInfo{Ref: "refs/heads/release-8.5", SHA: allowlistTestSHA})
		require.Error(t, err, ref)
	}
}

func TestGSACreateRejectsNonPRBeforeSourceReadOrPersistence(t *testing.T) {
	env := newAllowlistTestEnv(t, nil, nil)
	env.service.gsaSourceClient = func(string) (*github.Client, error) {
		t.Fatal("non-PR must be rejected before broker read")
		return nil, nil
	}
	for _, ref := range []string{"branch/master", "tag/v8.5.6", "commit/" + allowlistTestSHA, allowlistTestSHA, "pull/0", "pull/nope"} {
		_, err := env.service.Create(t.Context(), &devbuild.CreatePayload{Request: &devbuild.DevBuildSpec{Scenario: new("gsa"), Product: "tidb", GithubRepo: new(gsaTestFork), Edition: "community", Platform: LinuxAmd64, GitRef: ref}})
		require.Error(t, err, ref)
	}
	require.Zero(t, env.count(t))
	require.Zero(t, env.events())
}

func TestGSAPrivateForkTargetPreservesProductPolicy(t *testing.T) {
	env := newAllowlistTestEnv(t, []string{"pingcap/*", "tikv/*", "example/*"}, map[string]string{
		"tidb": "pingcap/tidb", "br": "pingcap/tidb", "pd": "tikv/pd", "tikv": "tikv/tikv", "custom": "example/custom-engine",
	})
	for _, tc := range []struct{ product, repo, edition, platform, ref string }{
		{"tidb", gsaTestFork, "community", LinuxAmd64, "pull/1"},
		{"pd", "tikv/pd-ghsa-aaaa-bbbb-cccc", "enterprise", LinuxArm64, "pull/2"},
		{"tikv", "tikv/tikv-ghsa-aaaa-bbbb-cccc", "fips", "linux", "pull/3"},
		{"br", gsaTestFork, "enterprise", DarwinArm64, "pull/4"},
		{"custom", "example/custom-engine-ghsa-aaaa-bbbb-cccc", "community", "linux", "pull/2"},
	} {
		t.Run(tc.product, func(t *testing.T) {
			r := &devbuild.DevBuildSpec{Scenario: new("gsa"), Product: tc.product, GithubRepo: new(tc.repo), Edition: tc.edition, Platform: tc.platform, GitRef: tc.ref}
			repo, edition, err := env.service.currentProducts().resolveBuildTarget(r)
			require.NoError(t, err)
			require.Equal(t, tc.repo, repo)
			require.Equal(t, tc.edition, edition)
		})
	}
	valid := devbuild.DevBuildSpec{Scenario: new("gsa"), Product: "tidb", GithubRepo: new(gsaTestFork), Edition: "community", Platform: LinuxAmd64, GitRef: "pull/1"}
	for _, mutate := range []func(*devbuild.DevBuildSpec){
		func(r *devbuild.DevBuildSpec) { r.GithubRepo = new("attacker/tidb-ghsa-aaaa-bbbb-cccc") },
		func(r *devbuild.DevBuildSpec) { r.GithubRepo = new("pingcap/tidb") },

		func(r *devbuild.DevBuildSpec) { r.Edition = "unknown" },
	} {
		r := valid
		mutate(&r)
		_, _, err := env.service.currentProducts().resolveBuildTarget(&r)
		require.Error(t, err)
	}
	// Ordinary scenarios still apply their unchanged repository policy.
	require.NoError(t, env.service.configureProducts(&config.Service{DevBuild: config.DevBuild{Products: map[string]config.DevBuildProduct{"tidb": {Repositories: []string{"pingcap/tidb"}}, "pd": {Repositories: []string{"tikv/pd"}}}}}))
	mismatch := valid
	mismatch.Product = "pd"
	_, _, mismatchErr := env.service.currentProducts().resolveBuildTarget(&mismatch)
	require.Error(t, mismatchErr)
	normal := valid
	normal.Scenario = new("dev")
	_, _, err := env.service.currentProducts().resolveBuildTarget(&normal)
	require.Error(t, err)
}

func TestGSATargetUsesConfiguredEditionRepositoryAndPluginPolicy(t *testing.T) {
	env := newAllowlistTestEnv(t, nil, nil)
	require.NoError(t, env.service.configureProducts(&config.Service{DevBuild: config.DevBuild{Products: map[string]config.DevBuildProduct{
		"tikv": {Repositories: []string{"tikv/tikv", "pingcap/ticse"}},
		"tidb": {Repositories: []string{"pingcap/tidb"}},
	}}}))
	request := &devbuild.DevBuildSpec{Scenario: new("gsa"), Product: "tikv", GithubRepo: new("pingcap/ticse-ghsa-aaaa-bbbb-cccc"), Edition: "nextgen", Platform: LinuxArm64, GitRef: "pull/1"}
	repo, edition, err := env.service.currentProducts().resolveBuildTarget(request)
	require.NoError(t, err)
	require.Equal(t, *request.GithubRepo, repo)
	require.Equal(t, "nextgen", edition)
	request.GithubRepo = new("tikv/tikv-ghsa-aaaa-bbbb-cccc")
	_, _, err = env.service.currentProducts().resolveBuildTarget(request)
	require.Error(t, err)
	request = &devbuild.DevBuildSpec{Scenario: new("gsa"), Product: "tidb", GithubRepo: new(gsaTestFork), Edition: "enterprise", Platform: LinuxArm64, GitRef: "pull/1", PluginGitRef: new("branch/release-8.5")}
	_, _, err = env.service.currentProducts().resolveBuildTarget(request)
	require.NoError(t, err)
	request.Edition = "community"
	_, _, err = env.service.currentProducts().resolveBuildTarget(request)
	require.Error(t, err)
}

func TestGSACreateAndRerunUseBrokerSourceAndKeepRecordedSHA(t *testing.T) {
	for _, tc := range []struct{ product, upstream string }{{"tidb", "pingcap/tidb"}, {"pd", "tikv/pd"}, {"tikv", "tikv/tikv"}} {
		t.Run(tc.product, func(t *testing.T) {
			fork := tc.upstream + "-ghsa-aaaa-bbbb-cccc"
			env := newAllowlistTestEnv(t, nil, map[string]string{tc.product: tc.upstream})
			var paths []string
			api := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				paths = append(paths, r.URL.Path)
				w.Header().Set("Content-Type", "application/json")
				switch {
				case strings.Contains(r.URL.Path, "/pulls/"):
					fmt.Fprintf(w, `{"head":{"sha":%q},"base":{"ref":"release-8.5"}}`, allowlistTestSHA)
				case strings.HasSuffix(r.URL.Path, "/commits/"+allowlistTestSHA):
					fmt.Fprintf(w, `{"sha":%q}`, allowlistTestSHA)
				default:
					http.NotFound(w, r)
				}
			}))
			defer api.Close()
			client, err := github.NewClient(github.WithHTTPClient(api.Client()), github.WithURLs(new(api.URL+"/"), nil))
			require.NoError(t, err)
			sourceCalls := 0
			env.service.gsaSourceClient = func(repo string) (*github.Client, error) {
				require.Equal(t, fork, repo)
				sourceCalls++
				return client, nil
			}
			created, err := env.service.Create(t.Context(), &devbuild.CreatePayload{CreatedBy: new("operator@pingcap.com"), Request: &devbuild.DevBuildSpec{Scenario: new("gsa"), Product: tc.product, GithubRepo: new(fork), Edition: "community", Platform: LinuxAmd64, GitRef: "pull/1"}})
			require.NoError(t, err)
			stored := env.db.DevBuild.GetX(t.Context(), created.ID)
			require.Equal(t, allowlistTestSHA, stored.GitHash)
			require.Equal(t, fork, stored.GithubRepo)
			require.Equal(t, 1, env.events())
			env.db.DevBuild.UpdateOne(stored).SetStatus("SUCCESS").SaveX(t.Context())
			rerun, err := env.service.Rerun(t.Context(), &devbuild.RerunPayload{ID: stored.ID})
			require.NoError(t, err)
			copied := env.db.DevBuild.GetX(t.Context(), rerun.ID)
			require.Equal(t, stored.GitHash, copied.GitHash)
			require.Equal(t, stored.GitRef, copied.GitRef)
			require.Equal(t, 2, sourceCalls)
			require.Equal(t, 2, env.events())
			require.Equal(t, []string{"/repos/" + fork + "/pulls/1", "/repos/" + fork + "/commits/" + allowlistTestSHA}, paths)
			// Revoked source authorization prevents a further rerun before recording it.
			env.service.gsaSourceClient = func(string) (*github.Client, error) { return nil, fmt.Errorf("source authorization denied") }
			_, err = env.service.Rerun(t.Context(), &devbuild.RerunPayload{ID: stored.ID})
			require.Error(t, err)
			require.Equal(t, 2, env.count(t))
			require.Equal(t, 2, env.events())
		})
	}
}

// Keep all test traffic local even if a regression tries to use the ordinary
// static GitHub credential after a broker failure.
type gsaTestTransport struct {
	broker      string
	base        http.RoundTripper
	githubCalls *int
}

func (t gsaTestTransport) RoundTrip(r *http.Request) (*http.Response, error) {
	if r.URL.Host == t.broker {
		return t.base.RoundTrip(r)
	}
	*t.githubCalls++
	return nil, fmt.Errorf("unexpected GitHub call after credential failure")
}
func TestGSASourceFactoryNeverFallsBackToStaticCredentials(t *testing.T) {
	for _, status := range []int{403, 404, 503} {
		t.Run(fmt.Sprint(status), func(t *testing.T) {
			brokerCalls := 0
			broker := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				brokerCalls++
				var request struct {
					Repo        string            `json:"repo"`
					Permissions map[string]string `json:"permissions"`
				}
				require.NoError(t, json.NewDecoder(r.Body).Decode(&request))
				require.Equal(t, gsaTestFork, request.Repo)
				require.Equal(t, map[string]string{"contents": "read"}, request.Permissions)
				w.WriteHeader(status)
			}))
			defer broker.Close()
			tokenFile := filepath.Join(t.TempDir(), "caller")
			require.NoError(t, os.WriteFile(tokenFile, []byte("test-only-caller"), 0600))
			original := http.DefaultTransport
			calls := 0
			url, err := url.Parse(broker.URL)
			require.NoError(t, err)
			http.DefaultTransport = gsaTestTransport{broker: url.Host, base: original, githubCalls: &calls}
			defer func() { http.DefaultTransport = original }()
			client, err := newGSASourceClientFactory(config.Github{BrokerURL: broker.URL, BrokerTokenFile: tokenFile, Token: "test-only-static-never-use"})(gsaTestFork)
			require.NoError(t, err)
			_, _, err = client.Git.GetRef(t.Context(), "pingcap", "tidb-ghsa-aaaa-bbbb-cccc", "refs/heads/main")
			require.Error(t, err)
			require.Equal(t, 1, brokerCalls)
			require.Zero(t, calls)
		})
	}
}
