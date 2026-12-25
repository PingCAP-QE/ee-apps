package impl

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/PingCAP-QE/ee-apps/shared/go/identity"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent"
	entdevbuild "github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent/devbuild"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/devbuild"
	devbuildsvr "github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/http/devbuild/server"
	"github.com/stretchr/testify/require"
	goahttp "goa.design/goa/v3/http"
)

func TestNormalizeBuildScenario(t *testing.T) {
	for _, tc := range []struct {
		scenario *string
		legacy   *bool
		want     string
		bad      bool
	}{
		{nil, nil, "dev", false}, {nil, new(true), "hotfix", false}, {nil, new(false), "dev", false},
		{new("dev"), nil, "dev", false}, {new("hotfix"), nil, "hotfix", false}, {new("gsa"), nil, "gsa", false},
		{new("dev"), new(true), "", true}, {new("hotfix"), new(false), "", true}, {new("gsa"), new(true), "", true},
		{new("unknown"), nil, "", true}, {new(""), nil, "", true},
	} {
		got, err := normalizeBuildScenario(tc.scenario, tc.legacy)
		require.Equal(t, tc.bad, err != nil)
		if !tc.bad {
			require.Equal(t, tc.want, got)
		}
	}
}

func TestScenarioMigrationIncludesLegacyRowsAndProtectsGSAReads(t *testing.T) {
	env := newAllowlistTestEnv(t, nil, nil)
	ctx := t.Context()
	legacy := env.db.DevBuild.Create().SetIsHotfix(true).SaveX(ctx)
	newHotfix := env.db.DevBuild.Create().SetScenario(entdevbuild.ScenarioHotfix).SetIsHotfix(false).SaveX(ctx)
	dev := env.db.DevBuild.Create().SaveX(ctx)
	gsa := env.db.DevBuild.Create().SetScenario(entdevbuild.ScenarioGsa).SaveX(ctx)
	list := func(ctx context.Context, p *devbuild.ListPayload) ([]*devbuild.DevBuild, error) {
		p.Page = 1
		p.PageSize = 30
		return env.service.List(ctx, p)
	}
	rows, err := list(ctx, &devbuild.ListPayload{Scenario: new("hotfix")})
	require.NoError(t, err)
	ids := []int{}
	for _, row := range rows {
		ids = append(ids, row.ID)
		require.Equal(t, "hotfix", *row.Spec.Scenario)
		require.True(t, *row.Spec.IsHotfix)
	}
	require.ElementsMatch(t, []int{legacy.ID, newHotfix.ID}, ids)
	rows, err = list(ctx, &devbuild.ListPayload{})
	require.NoError(t, err)
	require.Len(t, rows, 1)
	require.Equal(t, dev.ID, rows[0].ID)
	_, err = list(ctx, &devbuild.ListPayload{Scenario: new("gsa")})
	require.IsType(t, &devbuild.DevBuildUnauthorizedError{}, err)
	_, err = env.service.Get(ctx, &devbuild.GetPayload{ID: gsa.ID})
	require.IsType(t, &devbuild.DevBuildUnauthorizedError{}, err)
	loggedIn := identity.WithUser(ctx, identity.User{Email: "reader@pingcap.com"})
	rows, err = list(loggedIn, &devbuild.ListPayload{Scenario: new("gsa")})
	require.NoError(t, err)
	require.Len(t, rows, 1)
	_, err = env.service.Get(loggedIn, &devbuild.GetPayload{ID: gsa.ID})
	require.NoError(t, err)
}

func TestScenarioCreatePinsSceneAndRejectsInvalidGSA(t *testing.T) {
	env := newAllowlistTestEnv(t, nil, nil)
	for _, scenario := range []string{"unknown", "gsa"} {
		_, err := env.service.Create(t.Context(), &devbuild.CreatePayload{CreatedBy: new("operator@pingcap.com"), Request: &devbuild.DevBuildSpec{Scenario: &scenario, Product: "tidb", GitRef: "branch/master", Platform: LinuxAmd64}})
		require.Error(t, err)
		require.Zero(t, env.count(t))
		require.Zero(t, env.events())
	}
	created, err := env.service.Create(t.Context(), &devbuild.CreatePayload{CreatedBy: new("operator@pingcap.com"), Request: &devbuild.DevBuildSpec{Scenario: new("hotfix"), Product: "tidb", GitRef: "branch/master", Platform: LinuxAmd64}})
	require.NoError(t, err)
	require.Equal(t, "hotfix", *created.Spec.Scenario)
	stored := env.db.DevBuild.GetX(t.Context(), created.ID)
	stored = env.db.DevBuild.UpdateOne(stored).SetStatus("SUCCESS").SaveX(t.Context())
	rerun, err := env.service.Rerun(t.Context(), &devbuild.RerunPayload{Scenario: "hotfix", ID: stored.ID})
	require.NoError(t, err)
	copy := env.db.DevBuild.GetX(t.Context(), rerun.ID)
	require.Equal(t, stored.GitHash, copy.GitHash)
	require.Equal(t, stored.Scenario, copy.Scenario)
}

func TestScenarioCloudEventOnlySendsSceneAndUsesStoredEnum(t *testing.T) {
	s := &devbuildsrvc{}
	record := &ent.DevBuild{ID: 1, Scenario: new(entdevbuild.ScenarioHotfix), IsHotfix: false, GitRef: "branch/master", GithubRepo: "pingcap/tidb"}
	event, err := s.newDevBuildCloudEvent(record, LinuxAmd64, gitRefInfo{Ref: "refs/heads/master", SHA: allowlistTestSHA})
	require.NoError(t, err)
	require.Equal(t, ceTypeFakeGHPushDevBuild, event.Type())
	var payload struct {
		Tibuild map[string]string
	}
	require.NoError(t, json.Unmarshal(event.Data(), &payload))
	require.Equal(t, map[string]string{"scenario": "hotfix"}, payload.Tibuild)
	require.Equal(t, "hotfix", event.Extensions()["paramscenario"])
}

func TestScenarioHTTPDefaultsAndLegacyCreateCompatibility(t *testing.T) {
	for _, tc := range []struct {
		name, fields, want string
		bad                bool
	}{
		{"default", "", "dev", false},
		{"legacy-true", `,"isHotfix":true`, "hotfix", false},
		{"legacy-false", `,"isHotfix":false`, "dev", false},
		{"explicit-hotfix", `,"scenario":"hotfix"`, "hotfix", false},
		{"matching-inputs", `,"scenario":"hotfix","isHotfix":true`, "hotfix", false},
		{"conflict", `,"scenario":"dev","isHotfix":true`, "", true},
		{"unknown", `,"scenario":"unknown"`, "", true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			env := newAllowlistTestEnv(t, nil, nil)
			mux := goahttp.NewMuxer()
			devbuildsvr.Mount(mux, devbuildsvr.New(devbuild.NewEndpoints(env.service), mux, goahttp.RequestDecoder, goahttp.ResponseEncoder, nil, nil))
			body := `{"request":{"product":"tidb","edition":"community","gitRef":"branch/master","platform":"linux/amd64"` + tc.fields + `}}`
			request := httptest.NewRequestWithContext(identity.WithUser(t.Context(), identity.User{Email: "operator@pingcap.com"}), http.MethodPost, devbuildsvr.CreateDevbuildPath(), strings.NewReader(body))
			request.Header.Set("Content-Type", "application/json")
			response := httptest.NewRecorder()
			mux.ServeHTTP(response, request)
			if tc.bad {
				require.Equal(t, http.StatusBadRequest, response.Code, response.Body.String())
				require.Zero(t, env.count(t))
				require.Zero(t, env.events())
				return
			}
			require.Equal(t, http.StatusOK, response.Code, response.Body.String())
			stored := env.db.DevBuild.Query().OnlyX(t.Context())
			require.Equal(t, tc.want, recordBuildScenario(stored))
			require.NotNil(t, stored.Scenario)
			require.Equal(t, tc.want == "hotfix", stored.IsHotfix)
			require.Equal(t, 1, env.events())
		})
	}
}

func TestLegacyScenarioReadsDoNotRewriteAndRerunsPersistEnum(t *testing.T) {
	env := newAllowlistTestEnv(t, nil, nil)
	legacy := env.db.DevBuild.Create().SetIsHotfix(true).SetProduct("tidb").SetGithubRepo("pingcap/tidb").SetGitRef("branch/master").SetGitHash(allowlistTestSHA).SetPlatform(LinuxAmd64).SetStatus("SUCCESS").SaveX(t.Context())
	got, err := env.service.Get(t.Context(), &devbuild.GetPayload{ID: legacy.ID})
	require.NoError(t, err)
	require.Equal(t, "hotfix", *got.Spec.Scenario)
	require.Nil(t, env.db.DevBuild.GetX(t.Context(), legacy.ID).Scenario, "read compatibility must not mutate historical rows")
	rerun, err := env.service.Rerun(t.Context(), &devbuild.RerunPayload{Scenario: "hotfix", ID: legacy.ID})
	require.NoError(t, err)
	stored := env.db.DevBuild.GetX(t.Context(), rerun.ID)
	require.Equal(t, new(entdevbuild.ScenarioHotfix), stored.Scenario)
	require.Equal(t, legacy.GitHash, stored.GitHash)
}

func TestGSACommonNotificationsAreNotDelivered(t *testing.T) {
	// The nil notifier has no client; the GSA guard must precede client access.
	var notifier LarkNotifier
	state, err := notifier.Notify(t.Context(), &ent.DevBuild{Scenario: new(entdevbuild.ScenarioGsa)})
	require.NoError(t, err)
	require.Nil(t, state)
}
