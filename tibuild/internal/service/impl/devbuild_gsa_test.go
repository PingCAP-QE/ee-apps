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

func TestGSASyntheticEventsUseExistingSourceFields(t *testing.T) {
	s := &devbuildsrvc{}
	for _, ref := range []string{"branch/release-8.5", "pull/1", "commit/" + allowlistTestSHA} {
		record := &ent.DevBuild{ID: 42, Product: "tidb", Scenario: new(entdevbuild.ScenarioGsa), GithubRepo: gsaTestFork, GitRef: ref, GitHash: allowlistTestSHA}
		event, err := s.newDevBuildCloudEvent(record, LinuxAmd64, gitRefInfo{Ref: "refs/heads/release-8.5", BaseRef: "release-8.5", SHA: allowlistTestSHA})
		require.NoError(t, err)
		kind := "push"
		if ref == "pull/1" {
			kind = "pull_request"
		}
		require.Equal(t, "net.pingcap.tibuild.gsa."+kind, event.Type())
		var body map[string]any
		require.NoError(t, json.Unmarshal(event.Data(), &body))
		require.Equal(t, map[string]any{"scenario": "gsa"}, body["tibuild"])
		require.Equal(t, gsaTestFork, body["repository"].(map[string]any)["full_name"])
		require.Equal(t, allowlistTestSHA, event.Extensions()["paramgitrevision"])
	}
}

func TestGSAPrivateForkTargetPreservesProductPolicy(t *testing.T) {
	env := newAllowlistTestEnv(t, nil, nil)
	valid := devbuild.DevBuildSpec{Scenario: new("gsa"), Product: "tidb", GithubRepo: new(gsaTestFork), Edition: "community", Platform: LinuxAmd64, GitRef: "pull/1"}
	repo, edition, err := env.service.currentProducts().resolveBuildTarget(&valid)
	require.NoError(t, err)
	require.Equal(t, gsaTestFork, repo)
	require.Equal(t, "community", edition)
	for _, mutate := range []func(*devbuild.DevBuildSpec){
		func(r *devbuild.DevBuildSpec) { r.GithubRepo = new("attacker/tidb-ghsa-aaaa-bbbb-cccc") },
		func(r *devbuild.DevBuildSpec) { r.GithubRepo = new("pingcap/tidb") },
		func(r *devbuild.DevBuildSpec) { r.Product = "pd" },
		func(r *devbuild.DevBuildSpec) { r.Platform = DarwinArm64 },
		func(r *devbuild.DevBuildSpec) { r.GitRef = "tag/v8.5.6" },
		func(r *devbuild.DevBuildSpec) { r.Edition = "enterprise" },
	} {
		r := valid
		mutate(&r)
		_, _, err := env.service.currentProducts().resolveBuildTarget(&r)
		require.Error(t, err)
	}
	// A fork-shaped name does not widen ordinary dev/hotfix repository access.
	normal := valid
	normal.Scenario = new("dev")
	_, _, err = env.service.currentProducts().resolveBuildTarget(&normal)
	require.Error(t, err)
}

func TestGSACreateAndRerunUseBrokerSourceAndKeepRecordedSHA(t *testing.T) {
	env := newAllowlistTestEnv(t, nil, nil)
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
		require.Equal(t, gsaTestFork, repo)
		sourceCalls++
		return client, nil
	}
	created, err := env.service.Create(t.Context(), &devbuild.CreatePayload{CreatedBy: new("operator@pingcap.com"), Request: &devbuild.DevBuildSpec{Scenario: new("gsa"), Product: "tidb", GithubRepo: new(gsaTestFork), Edition: "community", Platform: LinuxAmd64, GitRef: "pull/1"}})
	require.NoError(t, err)
	stored := env.db.DevBuild.GetX(t.Context(), created.ID)
	require.Equal(t, allowlistTestSHA, stored.GitHash)
	require.Equal(t, gsaTestFork, stored.GithubRepo)
	require.Equal(t, 1, env.events())
	env.db.DevBuild.UpdateOne(stored).SetStatus("SUCCESS").SaveX(t.Context())
	rerun, err := env.service.Rerun(t.Context(), &devbuild.RerunPayload{ID: stored.ID})
	require.NoError(t, err)
	copied := env.db.DevBuild.GetX(t.Context(), rerun.ID)
	require.Equal(t, stored.GitHash, copied.GitHash)
	require.Equal(t, stored.GitRef, copied.GitRef)
	require.Equal(t, 2, sourceCalls)
	require.Equal(t, 2, env.events())
	require.Equal(t, []string{"/repos/" + gsaTestFork + "/pulls/1", "/repos/" + gsaTestFork + "/commits/" + allowlistTestSHA}, paths)
	// Revoked source authorization prevents a further rerun before recording it.
	env.service.gsaSourceClient = func(string) (*github.Client, error) { return nil, fmt.Errorf("source authorization denied") }
	_, err = env.service.Rerun(t.Context(), &devbuild.RerunPayload{ID: stored.ID})
	require.Error(t, err)
	require.Equal(t, 2, env.count(t))
	require.Equal(t, 2, env.events())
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
