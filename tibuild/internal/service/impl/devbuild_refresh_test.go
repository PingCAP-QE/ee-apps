package impl

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/PingCAP-QE/ee-apps/shared/go/identity"
	entdevbuild "github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent/devbuild"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/database/schema"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/devbuild"
	devbuildsvr "github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/http/devbuild/server"
	tibuildidentity "github.com/PingCAP-QE/ee-apps/tibuild/pkg/identity"
	"github.com/stretchr/testify/require"
	tknv1 "github.com/tektoncd/pipeline/pkg/apis/pipeline/v1"
	goahttp "goa.design/goa/v3/http"
)

func TestRefreshHTTP(t *testing.T) {
	env := newAllowlistTestEnv(t, nil, nil)
	mux := goahttp.NewMuxer()
	devbuildsvr.Mount(mux, devbuildsvr.New(devbuild.NewEndpoints(env.service), mux, goahttp.RequestDecoder, goahttp.ResponseEncoder, nil, nil))
	ctx := tibuildidentity.WithGatewayBuildListener(identity.WithUser(t.Context(), identity.User{Browser: true, Email: "builder@example.com"}))
	call := func(method, path, body string, want int) string {
		t.Helper()
		req := httptest.NewRequestWithContext(ctx, method, path, strings.NewReader(body))
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		mux.ServeHTTP(w, req)
		require.Equal(t, want, w.Code, "%s %s", path, w.Body.String())
		return w.Body.String()
	}
	const path = "/api/v2/builds/refresh"
	const legacy = "/api/v2/devbuilds"
	const body = `{"request":{"product":"tidb","githubRepo":"pingcap/tidb","edition":"community","platform":"linux","gitRef":"branch/master"}}`
	for _, ref := range []string{"tag/v8.5.0", "pull/1", "commit/" + allowlistTestSHA, "branch/bad..branch"} {
		call("POST", path, strings.Replace(body, "branch/master", ref, 1), 400)
	}
	for _, extra := range []string{`"scenario":"dev"`, `"builderImg":"custom"`, `"version":"v1.2.3"`, `"pluginGitRef":"branch/other"`} {
		call("POST", path, strings.Replace(body, `"product"`, extra+`,"product"`, 1), 400)
	}
	call("POST", legacy, strings.Replace(body, `"product"`, `"scenario":"refresh","product"`, 1), 400)
	require.Zero(t, env.events())
	old := env.db.DevBuild.Create().SetStatus("SUCCESS").SaveX(ctx)
	call("POST", fmt.Sprintf("%s/%d/rerun", path, old.ID), "", 404)
	var created devbuildsvr.CreateByScenarioResponseBody
	require.NoError(t, json.Unmarshal([]byte(call("POST", path, body, 200)), &created))
	require.Equal(t, 2, env.events())
	id := created.ID
	detail := fmt.Sprintf("%s/%d", path, id)
	call("GET", detail, "", 200)
	call("GET", fmt.Sprintf("/api/v2/builds/dev/%d", id), "", 404)
	var rows devbuildsvr.ListByScenarioResponseBody
	require.NoError(t, json.Unmarshal([]byte(call("GET", path, "", 200)), &rows))
	require.Len(t, rows, 1)
	require.Equal(t, id, rows[0].ID)
	call("POST", detail+"/rerun", "", 400)
	call("POST", fmt.Sprintf("%s/%d/rerun", legacy, id), "", 404)
	// Replace the recorded hash with an older one. Resolving HEAD again would return allowlistTestSHA.
	sha := strings.Repeat("b", 40)
	record := env.db.DevBuild.UpdateOneID(id).SetStatus("SUCCESS").SetGitHash(sha).SaveX(ctx)
	events, err := env.service.newDevBuildCloudEvents(record, gitRefInfoFromRecord(record))
	require.NoError(t, err)
	require.Len(t, events, 2)
	for i, event := range events {
		require.Equal(t, "net.pingcap.tibuild.refresh.push", event.Type())
		var data struct {
			Ref, After string
			Tibuild    map[string]string
			Deleted    *bool
		}
		require.NoError(t, json.Unmarshal(event.Data(), &data))
		require.Equal(t, "refs/heads/master", data.Ref)
		require.Equal(t, sha, data.After)
		require.Equal(t, new(false), data.Deleted)
		require.Equal(t, map[string]string{"scenario": "refresh", "product": "tidb", "edition": "community", "platform": []string{LinuxAmd64, LinuxArm64}[i]}, data.Tibuild)
	}
	var rerun devbuildsvr.RerunResponseBody
	require.NoError(t, json.Unmarshal([]byte(call("POST", detail+"/rerun", "", 200)), &rerun))
	require.NotEqual(t, id, rerun.ID)
	require.Equal(t, sha, env.db.DevBuild.GetX(ctx, rerun.ID).GitHash)
	require.Equal(t, 4, env.events())
	env.db.DevBuild.UpdateOneID(id).SetGitHash("").ExecX(ctx)
	call("POST", detail+"/rerun", "", 400)
}

func TestRefreshTriggerTimeout(t *testing.T) {
	env := newAllowlistTestEnv(t, nil, nil)
	ctx := t.Context()
	env.service.reconcilerSince = time.Hour
	start := time.Now().Add(-2 * refreshDiscoveryTimeout)
	missing := env.db.DevBuild.Create().SetScenario(entdevbuild.ScenarioRefresh).SetPlatform(LinuxAmd64).SetCreatedAt(start).SaveX(ctx)
	fresh := env.db.DevBuild.Create().SetScenario(entdevbuild.ScenarioRefresh).SetPlatform(LinuxAmd64).SetCreatedAt(time.Now()).SaveX(ctx)
	other := env.db.DevBuild.Create().SetPlatform(LinuxAmd64).SetCreatedAt(start).SaveX(ctx)
	env.service.Reconcile(ctx)
	failed := env.db.DevBuild.GetX(ctx, missing.ID)
	require.Equal(t, "ERROR", failed.Status)
	require.Contains(t, failed.ErrMsg, LinuxAmd64)
	for _, id := range []int{fresh.ID, other.ID} {
		require.Equal(t, "PENDING", env.db.DevBuild.GetX(ctx, id).Status)
	}
	run := reconcileTestPipelineRun("amd64", start)
	require.NoError(t, env.service.updateBuildFromPipelineRuns(ctx, fresh.Update().SetCreatedAt(start).SaveX(ctx), []tknv1.PipelineRun{run}))
	require.Equal(t, "PROCESSING", env.db.DevBuild.GetX(ctx, fresh.ID).Status)
	both := env.db.DevBuild.Create().SetScenario(entdevbuild.ScenarioRefresh).SetPlatform("linux").SetCreatedAt(start).SaveX(ctx)
	require.NoError(t, env.service.updateBuildFromPipelineRuns(ctx, both, []tknv1.PipelineRun{run}))
	partial := env.db.DevBuild.GetX(ctx, both.ID)
	require.Equal(t, "FAILURE", partial.Status)
	require.Contains(t, partial.ErrMsg, LinuxArm64)
	gateway := tibuildidentity.WithGatewayBuildListener(identity.WithUser(ctx, identity.User{Browser: true, Email: "owner@example.com"}))
	partial = partial.Update().SetCreatedBy("owner@example.com").SaveX(ctx)
	details, err := env.service.GetByScenario(gateway, &devbuild.GetByScenarioPayload{Scenario: "refresh", ID: partial.ID})
	require.NoError(t, err)
	require.False(t, details.Permissions.CanRerun)
	_, err = env.service.Rerun(gateway, &devbuild.RerunPayload{Scenario: "refresh", ID: partial.ID})
	require.Error(t, err)
	run.Status.Conditions[0].Status = "True"
	run.Status.Conditions[0].Reason = "Succeeded"
	require.NoError(t, env.service.updateBuildFromPipelineRuns(ctx, partial, []tknv1.PipelineRun{run}))
	details, err = env.service.GetByScenario(gateway, &devbuild.GetByScenarioPayload{Scenario: "refresh", ID: partial.ID})
	require.NoError(t, err)
	require.True(t, details.Permissions.CanRerun)
	require.Equal(t, "ERROR", string(details.Status.Status))
}

func TestRefreshRequiresScenarioGateway(t *testing.T) {
	env := newAllowlistTestEnv(t, nil, nil)
	build := env.db.DevBuild.Create().SetScenario(entdevbuild.ScenarioRefresh).SetStatus("SUCCESS").SaveX(t.Context())
	for _, u := range []identity.User{{Email: "direct@example.com", Browser: true}, {Email: "machine@example.com", Service: true}} {
		ctx := identity.WithUser(t.Context(), u)
		var forbidden *devbuild.DevBuildForbiddenError
		_, err := env.service.CreateByScenario(ctx, &devbuild.CreateByScenarioPayload{Scenario: "refresh", Request: &devbuild.DevBuildSpec{GitRef: "branch/master"}})
		require.ErrorAs(t, err, &forbidden)
		_, err = env.service.Rerun(ctx, &devbuild.RerunPayload{Scenario: "refresh", ID: build.ID})
		require.ErrorAs(t, err, &forbidden)
		_, err = env.service.Get(ctx, &devbuild.GetPayload{ID: build.ID})
		require.ErrorAs(t, err, &forbidden)
		_, err = env.service.List(ctx, &devbuild.ListPayload{Scenario: new("refresh")})
		require.ErrorAs(t, err, &forbidden)
	}
	require.Zero(t, env.events())
}

func TestRefreshPartialDispatch(t *testing.T) {
	env := newAllowlistTestEnv(t, nil, nil)
	listener := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body struct{ Tibuild map[string]string }
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Error(err)
		}
		if body.Tibuild["platform"] == LinuxArm64 {
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		w.Header().Set("Ce-Id", "event-amd64")
		w.Header().Set("Ce-Specversion", "1.0")
		w.Header().Set("Ce-Source", "test")
		w.Header().Set("Ce-Type", "accepted")
		w.WriteHeader(http.StatusAccepted)
	}))
	defer listener.Close()
	client, err := newTektonCloudEventClient(listener.URL, "test-secret", env.service.logger)
	require.NoError(t, err)
	env.service.tektonCloudEventClient = client
	ctx := t.Context()
	row := env.db.DevBuild.Create().SetScenario(entdevbuild.ScenarioRefresh).SetProduct("tidb").SetGithubRepo("pingcap/tidb").SetEdition("community").SetGitRef("branch/master").SetGitHash(allowlistTestSHA).SetPlatform("linux").SaveX(ctx)
	_, err = env.service.triggerTknBuild(ctx, row, gitRefInfoFromRecord(row))
	require.Error(t, err)
	row = env.db.DevBuild.GetX(ctx, row.ID)
	require.Equal(t, "FAILURE", row.Status)
	require.Equal(t, []string{"event-amd64"}, row.TektonStatus.TriggersEventIds)
}

func TestRefreshDashboardUnavailable(t *testing.T) {
	env := newAllowlistTestEnv(t, nil, nil)
	ctx := t.Context()
	env.service.reconcilerSince = time.Hour
	build := env.db.DevBuild.Create().SetScenario(entdevbuild.ScenarioRefresh).
		SetPlatform(LinuxArm64).SetTektonStatus(schema.TektonStatus{TriggersEventIds: []string{"accepted"}}).
		SetCreatedAt(time.Now().Add(-2 * refreshDiscoveryTimeout)).SaveX(ctx)
	// No dashboard configured: discovery has failed, not returned an empty list.
	env.service.Reconcile(ctx)
	require.Equal(t, "PENDING", env.db.DevBuild.GetX(ctx, build.ID).Status)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write([]byte(`{"items":[]}`))
	}))
	defer server.Close()
	env.service.dashboardAPIURL = server.URL
	env.service.Reconcile(ctx)
	require.Equal(t, "ERROR", env.db.DevBuild.GetX(ctx, build.ID).Status)
}
