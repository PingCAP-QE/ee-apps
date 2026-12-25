package impl

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/PingCAP-QE/ee-apps/shared/go/identity"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/devbuild"
	devbuildsvr "github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/http/devbuild/server"
	tibuildidentity "github.com/PingCAP-QE/ee-apps/tibuild/pkg/identity"
	"github.com/google/go-github/v93/github"
	"github.com/stretchr/testify/require"
	goahttp "goa.design/goa/v3/http"
)

func TestBuildPathsHTTPContract(t *testing.T) {
	env := newAllowlistTestEnv(t, nil, nil)
	gh := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/repos/"+gsaTestFork+"/commits/"+allowlistTestSHA {
			w.Header().Set("Content-Type", "application/json")
			fmt.Fprintf(w, `{"sha":%q}`, allowlistTestSHA)
			return
		}
		if r.URL.Path != "/repos/"+gsaTestFork+"/pulls/1" {
			http.NotFound(w, r)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprintf(w, `{"head":{"sha":%q},"base":{"ref":"master"}}`, allowlistTestSHA)
	}))
	t.Cleanup(gh.Close)
	client, err := github.NewClient(github.WithHTTPClient(gh.Client()), github.WithURLs(new(gh.URL+"/"), nil))
	require.NoError(t, err)
	env.service.gsaSourceClient = func(repo string) (*github.Client, error) {
		if repo != gsaTestFork {
			return nil, fmt.Errorf("unexpected GSA source %s", repo)
		}
		return client, nil
	}

	mux := goahttp.NewMuxer()
	devbuildsvr.Mount(mux, devbuildsvr.New(devbuild.NewEndpoints(env.service), mux, goahttp.RequestDecoder, goahttp.ResponseEncoder, nil, nil))
	call := func(t *testing.T, ctx context.Context, method, path, body string, status int) string {
		t.Helper()
		req := httptest.NewRequestWithContext(ctx, method, path, strings.NewReader(body))
		req.Header.Set("Content-Type", "application/json")
		rec := httptest.NewRecorder()
		mux.ServeHTTP(rec, req)
		require.Equal(t, status, rec.Code, "%s %s: %s", method, path, rec.Body)
		return rec.Body.String()
	}

	const legacyPath = "/api/v2/devbuilds"
	const buildPath = "/api/v2/builds/"
	ctx := identity.WithUser(t.Context(), identity.User{Email: "operator@pingcap.com"})
	legacyDev := env.db.DevBuild.Create().SaveX(ctx)
	legacyHotfix := env.db.DevBuild.Create().SetIsHotfix(true).SaveX(ctx)
	for _, tc := range []struct {
		scenario, gitRef, repo, legacyCreateField, legacyListQuery, otherScenario string
		wantListSize                                                              int
		oldID                                                                     int
	}{
		{
			scenario: "dev", gitRef: "branch/master", repo: "pingcap/tidb",
			otherScenario: "hotfix", wantListSize: 3, oldID: legacyDev.ID,
		},
		{
			scenario: "hotfix", gitRef: "branch/master", repo: "pingcap/tidb",
			legacyCreateField: `,"isHotfix":true`, legacyListQuery: "hotfix=true&",
			otherScenario: "gsa", wantListSize: 3, oldID: legacyHotfix.ID,
		},
		{
			scenario: "gsa", gitRef: "pull/1", repo: gsaTestFork,
			legacyCreateField: `,"scenario":"gsa"`, legacyListQuery: "scenario=gsa&",
			otherScenario: "dev", wantListSize: 2,
		},
	} {
		t.Run(tc.scenario, func(t *testing.T) {
			path := buildPath + tc.scenario
			makeBody := func(fields string) string {
				return fmt.Sprintf(`{"request":{"product":"tidb","edition":"community","platform":"linux/amd64","gitRef":%q,"githubRepo":%q%s}}`, tc.gitRef, tc.repo, fields)
			}
			countBefore, eventsBefore := env.count(t), env.events()
			body := call(t, ctx, http.MethodPost, path, makeBody(""), http.StatusOK)
			oldBody := call(t, ctx, http.MethodPost, legacyPath, makeBody(tc.legacyCreateField), http.StatusOK)
			require.Equal(t, countBefore+2, env.count(t))
			require.Equal(t, eventsBefore+2, env.events())
			created := make([]devbuildsvr.CreateResponseBody, 2)
			for i, response := range []string{body, oldBody} {
				require.NoError(t, json.Unmarshal([]byte(response), &created[i]))
				build := created[i]
				stored := env.db.DevBuild.GetX(ctx, build.ID)
				require.Equal(t, tc.scenario, string(*stored.Scenario))
				require.Equal(t, tc.scenario == "hotfix", stored.IsHotfix)
				require.Equal(t, tc.gitRef, stored.GitRef)
				require.Equal(t, tc.repo, stored.GithubRepo)
				require.Equal(t, allowlistTestSHA, stored.GitHash)
				require.Equal(t, tc.scenario, *build.Spec.Scenario)

				detailPath := fmt.Sprintf("%s/%d", path, build.ID)
				legacyDetailPath := fmt.Sprintf("%s/%d", legacyPath, build.ID)
				detail := call(t, ctx, http.MethodGet, detailPath, "", http.StatusOK)
				require.JSONEq(t, call(t, ctx, http.MethodGet, legacyDetailPath, "", http.StatusOK), detail)
				call(t, ctx, http.MethodGet, fmt.Sprintf("%s%s/%d", buildPath, tc.otherScenario, build.ID), "", http.StatusNotFound)
				if tc.scenario == "gsa" {
					call(t, t.Context(), http.MethodGet, detailPath, "", http.StatusUnauthorized)
					call(t, t.Context(), http.MethodGet, legacyDetailPath, "", http.StatusUnauthorized)
				}
			}

			call(t, ctx, http.MethodPost, path, makeBody(`,"scenario":"`+tc.otherScenario+`"`), http.StatusBadRequest)
			require.Equal(t, countBefore+2, env.count(t))
			require.Equal(t, eventsBefore+2, env.events())

			const sorted = "sort=createdAt&direction=asc"
			list := call(t, ctx, http.MethodGet, path+"?"+sorted, "", http.StatusOK)
			require.JSONEq(t, call(t, ctx, http.MethodGet, legacyPath+"?"+tc.legacyListQuery+sorted, "", http.StatusOK), list)
			var rows devbuildsvr.ListResponseBody
			require.NoError(t, json.Unmarshal([]byte(list), &rows))
			require.Len(t, rows, tc.wantListSize)
			for _, row := range rows {
				require.Equal(t, tc.scenario, *row.Spec.Scenario)
			}
			filters := fmt.Sprintf("scope=mine&page=1&pageSize=1&product=tidb&q=%d", created[0].ID)
			filtered := call(t, ctx, http.MethodGet, path+"?"+filters, "", http.StatusOK)
			require.JSONEq(t, call(t, ctx, http.MethodGet, legacyPath+"?"+tc.legacyListQuery+filters, "", http.StatusOK), filtered)
			require.NoError(t, json.Unmarshal([]byte(filtered), &rows))
			require.Len(t, rows, 1)
			require.Equal(t, created[0].ID, rows[0].ID)
			if tc.scenario == "gsa" {
				call(t, t.Context(), http.MethodGet, path, "", http.StatusUnauthorized)
				call(t, t.Context(), http.MethodGet, legacyPath+"?scenario=gsa", "", http.StatusUnauthorized)
				browser := identity.WithUser(t.Context(), identity.User{Email: "reader@pingcap.com", Browser: true})
				idPath := fmt.Sprintf("/%d", created[0].ID)
				call(t, browser, http.MethodGet, legacyPath+"?scenario=gsa", "", http.StatusForbidden)
				call(t, browser, http.MethodGet, legacyPath+idPath, "", http.StatusForbidden)
				call(t, browser, http.MethodGet, path+idPath, "", http.StatusForbidden)
				gateway := tibuildidentity.WithGatewayBuildListener(browser)
				call(t, gateway, http.MethodGet, path, "", http.StatusOK)
				call(t, gateway, http.MethodGet, path+idPath, "", http.StatusOK)
				call(t, gateway, http.MethodPost, path, makeBody(""), http.StatusOK)
			}
			id := created[0].ID
			browser := identity.WithUser(t.Context(), identity.User{Email: "operator@pingcap.com", Browser: true})
			gateway := tibuildidentity.WithGatewayBuildListener(browser)
			env.db.DevBuild.UpdateOneID(id).SetStatus("SUCCESS").ExecX(ctx)
			suffix := fmt.Sprintf("/%d/rerun", id)
			before := env.events()
			call(t, gateway, http.MethodPost, legacyPath+suffix, "", http.StatusNotFound)
			call(t, gateway, http.MethodPost, buildPath+tc.otherScenario+suffix, "", http.StatusNotFound)
			call(t, gateway, http.MethodPost, buildPath+"unknown"+suffix, "", http.StatusBadRequest)
			if tc.scenario != "dev" {
				call(t, browser, http.MethodPost, path+suffix, "", http.StatusForbidden)
				browser = gateway
			}
			require.Equal(t, before, env.events())
			var replay devbuildsvr.RerunResponseBody
			require.NoError(t, json.Unmarshal([]byte(call(t, browser, http.MethodPost, path+suffix, "", http.StatusOK)), &replay))
			require.NotEqual(t, id, replay.ID)
			require.Equal(t, tc.scenario, *replay.Spec.Scenario)
			require.Equal(t, allowlistTestSHA, *replay.Spec.GitHash)
			require.Equal(t, before+1, env.events())
			if tc.oldID != 0 {
				call(t, ctx, http.MethodGet, fmt.Sprintf("%s/%d", path, tc.oldID), "", http.StatusOK)
				require.Nil(t, env.db.DevBuild.GetX(ctx, tc.oldID).Scenario)
			}
		})
	}

	t.Run("unsupported scenario", func(t *testing.T) {
		countBefore, eventsBefore := env.count(t), env.events()
		call(t, ctx, http.MethodGet, buildPath+"release", "", http.StatusBadRequest)
		call(t, ctx, http.MethodGet, buildPath+"release/1", "", http.StatusBadRequest)
		call(t, ctx, http.MethodPost, buildPath+"release", `{"request":{"product":"tidb","edition":"community","platform":"linux/amd64","gitRef":"branch/master"}}`, http.StatusBadRequest)
		require.Equal(t, countBefore, env.count(t))
		require.Equal(t, eventsBefore, env.events())
	})
}
