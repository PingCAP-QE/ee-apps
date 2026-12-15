package impl

import (
	"context"
	"encoding/json"
	"testing"

	"github.com/PingCAP-QE/ee-apps/shared/go/identity"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent"
	entdevbuild "github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent/devbuild"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/devbuild"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/config"
	"github.com/stretchr/testify/require"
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

func TestScenarioCreatePinsRegistryAndRejectsUnconnectedGSA(t *testing.T) {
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
	require.Equal(t, "us-docker.pkg.dev/pingcap-testing-account/hotfix", stored.Registry)
	stored = env.db.DevBuild.UpdateOne(stored).SetStatus("SUCCESS").SaveX(t.Context())
	require.NoError(t, env.service.configureProducts(&config.Service{ProductRepoMap: map[string]string{"tidb": "pingcap/tidb"}, DevBuild: config.DevBuild{ScenarioRegistries: map[string]string{"hotfix": "us-docker.pkg.dev/project/reconfigured"}}}))
	rerun, err := env.service.Rerun(t.Context(), &devbuild.RerunPayload{ID: stored.ID})
	require.NoError(t, err)
	copy := env.db.DevBuild.GetX(t.Context(), rerun.ID)
	require.Equal(t, stored.Registry, copy.Registry)
	require.Equal(t, stored.GitHash, copy.GitHash)
	require.Equal(t, stored.Scenario, copy.Scenario)
}

func TestScenarioCloudEventUsesSignedBodyMappingAndStoredEnum(t *testing.T) {
	s := &devbuildsrvc{}
	record := &ent.DevBuild{ID: 1, Scenario: new(entdevbuild.ScenarioHotfix), IsHotfix: false, Registry: "us-docker.pkg.dev/project/custom-hotfix", GitRef: "branch/master", GithubRepo: "pingcap/tidb"}
	event, err := s.newDevBuildCloudEvent(record, LinuxAmd64, gitRefInfo{Ref: "refs/heads/master", SHA: allowlistTestSHA})
	require.NoError(t, err)
	require.Equal(t, ceTypeFakeGHPushHotfixBuild, event.Type())
	var payload struct {
		Tibuild struct{ Scenario, Registry string }
	}
	require.NoError(t, json.Unmarshal(event.Data(), &payload))
	require.Equal(t, "hotfix", payload.Tibuild.Scenario)
	require.Equal(t, record.Registry, payload.Tibuild.Registry)
	require.Equal(t, "hotfix", event.Extensions()["paramscenario"])
}

func TestScenarioCreateUsesConfiguredDestination(t *testing.T) {
	env := newAllowlistTestEnv(t, nil, nil)
	registry := "europe-docker.pkg.dev/build-project/custom-dev"
	require.NoError(t, env.service.configureProducts(&config.Service{
		ProductRepoMap: map[string]string{"tidb": "pingcap/tidb"},
		DevBuild:       config.DevBuild{ScenarioRegistries: map[string]string{"dev": registry}},
	}))
	created, err := env.service.Create(t.Context(), &devbuild.CreatePayload{
		CreatedBy: new("operator@pingcap.com"),
		Request:   &devbuild.DevBuildSpec{Scenario: new("dev"), Product: "tidb", GitRef: "branch/master", Platform: LinuxAmd64},
	})
	require.NoError(t, err)
	stored := env.db.DevBuild.GetX(t.Context(), created.ID)
	require.Equal(t, registry, stored.Registry)
	_, err = env.service.Create(t.Context(), &devbuild.CreatePayload{
		Request: &devbuild.DevBuildSpec{Scenario: new("hotfix"), Product: "tidb", GitRef: "branch/master", Platform: LinuxAmd64},
	})
	require.Error(t, err, "an omitted explicit mapping must disable the scene")
	require.Equal(t, 1, env.count(t))
}

func TestGSACommonNotificationsAreNotDelivered(t *testing.T) {
	// The nil notifier has no client; the GSA guard must precede client access.
	var notifier LarkNotifier
	state, err := notifier.Notify(t.Context(), &ent.DevBuild{Scenario: new(entdevbuild.ScenarioGsa)})
	require.NoError(t, err)
	require.Nil(t, state)
}
