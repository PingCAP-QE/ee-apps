package impl

import (
	"context"
	"database/sql/driver"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/rs/zerolog"
	"github.com/stretchr/testify/require"
	tknv1 "github.com/tektoncd/pipeline/pkg/apis/pipeline/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	"github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent"
	entdevbuild "github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent/devbuild"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/database/schema"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/devbuild"
)

func TestEventIDWriteRetry(t *testing.T) {
	for _, failures := range []int{2, 3} {
		t.Run(fmt.Sprintf("%d transient failures", failures), func(t *testing.T) {
			ctx := t.Context()
			db := serverlessTestDB(t)
			row := db.DevBuild.Create().SetPlatform(LinuxAmd64).SetGitRef("branch/master").
				SetGitHash(allowlistTestSHA).SetGithubRepo("pingcap/tidb").SaveX(ctx)
			var sent atomic.Int32
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				sent.Add(1)
				w.Header().Set("Ce-Id", "event-amd64")
				w.Header().Set("Ce-Specversion", "1.0")
				w.Header().Set("Ce-Source", "test")
				w.Header().Set("Ce-Type", "accepted")
				w.WriteHeader(http.StatusAccepted)
			}))
			defer server.Close()
			logger := zerolog.Nop()
			client, err := newTektonCloudEventClient(server.URL, "", &logger)
			require.NoError(t, err)
			s := devbuildsrvc{dbClient: db, logger: &logger, tektonCloudEventClient: client}

			attempts := 0
			db.DevBuild.Use(func(next ent.Mutator) ent.Mutator {
				return ent.MutateFunc(func(ctx context.Context, m ent.Mutation) (ent.Value, error) {
					attempts++
					if attempts > failures {
						return next.Mutate(ctx, m)
					}
					if attempts == 2 {
						return nil, driver.ErrBadConn
					}
					return nil, context.DeadlineExceeded
				})
			})
			got, err := s.triggerTknBuild(ctx, row, gitRefInfoFromRecord(row))
			require.NoError(t, err)
			require.EqualValues(t, 1, sent.Load())
			require.Equal(t, storeRetryAttempts, attempts)
			require.Equal(t, []string{"event-amd64"}, got.TektonStatus.TriggersEventIds)
			stored := db.DevBuild.GetX(ctx, row.ID)
			if failures == storeRetryAttempts {
				require.Empty(t, stored.TektonStatus.TriggersEventIds)
			} else {
				require.Equal(t, got.TektonStatus, stored.TektonStatus)
			}
		})
	}
}

func TestSaveEventIDsAfterLostCommitResponse(t *testing.T) {
	ctx := t.Context()
	db := serverlessTestDB(t)
	row := db.DevBuild.Create().SaveX(ctx)
	s := devbuildsrvc{dbClient: db}
	db.DevBuild.Use(loseStoreMutationResponse)
	request, cancel := context.WithCancel(ctx)
	cancel() // The listener already accepted the event.
	got, err := s.saveEventIDs(request, row, []string{"accepted"}, false)
	require.NoError(t, err)
	require.Equal(t, []string{"accepted"}, got.TektonStatus.TriggersEventIds)
}

func TestEventIDWritersPreserveNewerState(t *testing.T) {
	ctx := t.Context()
	db := serverlessTestDB(t)
	row := db.DevBuild.Create().SetPlatform(LinuxAmd64).SetGitHash(allowlistTestSHA).
		SetCreatedAt(time.Now().Add(-time.Minute)).SaveX(ctx)
	logger := zerolog.Nop()
	s := devbuildsrvc{dbClient: db, logger: &logger}
	current := schema.TektonStatus{TriggersEventIds: []string{"original"}, Pipelines: []schema.TektonPipelineRun{{Name: "running"}}}
	// Keep the timestamp identical to exercise the extra guard on a stale read.
	row.Update().SetUpdatedAt(row.UpdatedAt).SetTektonStatus(current).ExecX(ctx)
	saved, err := s.saveEventIDs(ctx, row, []string{"late"}, false)
	require.NoError(t, err)
	require.Equal(t, current, saved.TektonStatus)
	require.NoError(t, s.updateBuildFromPipelineRuns(ctx, row, []tknv1.PipelineRun{annotatedRun(row, "amd64", "late")}))
	require.Equal(t, current, db.DevBuild.GetX(ctx, row.ID).TektonStatus)
}

func TestSaveEventIDsAfterPartialRecovery(t *testing.T) {
	ctx := t.Context()
	db := serverlessTestDB(t)
	logger := zerolog.Nop()
	s := devbuildsrvc{dbClient: db, logger: &logger}
	for _, tc := range []struct {
		name   string
		ids    []string
		failed bool
		want   string
	}{
		{"both accepted", []string{"amd", "arm"}, false, "PROCESSING"},
		{"second rejected", []string{"amd"}, true, "FAILURE"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			row := db.DevBuild.Create().SetPlatform("linux").SetScenario(entdevbuild.ScenarioRefresh).SaveX(ctx)
			// Recovery discovers the first run while dispatch waits for the second receipt.
			require.NoError(t, s.updateBuildFromPipelineRuns(ctx, db.DevBuild.GetX(ctx, row.ID), []tknv1.PipelineRun{annotatedRun(row, "amd64", "amd")}))
			_, err := s.saveEventIDs(ctx, row, tc.ids, tc.failed)
			require.NoError(t, err)
			got := db.DevBuild.GetX(ctx, row.ID)
			require.Equal(t, tc.want, got.Status)
			require.Equal(t, tc.ids, got.TektonStatus.TriggersEventIds)
			require.Len(t, got.TektonStatus.Pipelines, 1)
			if tc.failed {
				require.Contains(t, got.ErrMsg, "did not accept")
			}
		})
	}
}

func TestReconcileUnchangedRunSkipsWrite(t *testing.T) {
	ctx := t.Context()
	db := serverlessTestDB(t)
	logger := zerolog.Nop()
	s := devbuildsrvc{dbClient: db, logger: &logger}
	// Kubernetes decodes timestamps in time.Local. A zero-offset local time
	// round-trips through the stored JSON as UTC, even on a non-UTC test host.
	start := time.Now().Truncate(time.Second).In(time.FixedZone("local", 0))
	row := db.DevBuild.Create().SetPlatform("linux").SaveX(ctx)
	run := annotatedRun(&ent.DevBuild{CreatedAt: start}, "amd64", "amd")
	for range 3 {
		require.NoError(t, s.updateBuildFromPipelineRuns(ctx, row, []tknv1.PipelineRun{run}))
		row = db.DevBuild.GetX(ctx, row.ID)
		require.Equal(t, 1, row.TektonStatus.Revision)
	}
	require.Equal(t, "PROCESSING", row.Status)
}

func TestReconcileRejectsStaleProgress(t *testing.T) {
	ctx := t.Context()
	db := serverlessTestDB(t)
	logger := zerolog.Nop()
	s := devbuildsrvc{dbClient: db, logger: &logger}
	row := db.DevBuild.Create().SetPlatform("linux").SetStatus("PROCESSING").
		SetTektonStatus(schema.TektonStatus{TriggersEventIds: []string{"amd"}}).SaveX(ctx)
	row = db.DevBuild.GetX(ctx, row.ID)
	amd := annotatedRun(row, "amd64", "amd")
	arm := annotatedRun(row, "arm64", "arm")
	running := reconcileTestPipelineRun("arm64", row.CreatedAt)
	running.Labels = arm.Labels
	for _, runs := range [][]tknv1.PipelineRun{{amd}, {running}, {arm}} {
		require.NoError(t, s.updateBuildFromPipelineRuns(ctx, row, runs))
		// Both replicas see the same second, even when the status is still PROCESSING.
		current := row.Update().SetUpdatedAt(row.UpdatedAt).SaveX(ctx)
		require.Greater(t, current.TektonStatus.Revision, row.TektonStatus.Revision)
		stale := reconcileTestPipelineRun("amd64", row.CreatedAt)
		require.NoError(t, s.updateBuildFromPipelineRuns(ctx, row, []tknv1.PipelineRun{stale}))
		got := db.DevBuild.GetX(ctx, row.ID)
		require.Equal(t, current.TektonStatus, got.TektonStatus)
		require.Equal(t, current.Status, got.Status)
		row = current
	}
	require.Equal(t, "SUCCESS", row.Status)
}

func TestReconcileSkipsDryRun(t *testing.T) {
	ctx := t.Context()
	env := newAllowlistTestEnv(t, []string{"pingcap/tidb"}, nil)
	_, err := env.service.Create(ctx, &devbuild.CreatePayload{
		Dryrun: true, CreatedBy: new("test@example.com"),
		Request: &devbuild.DevBuildSpec{Product: "tidb", GitRef: "branch/master", Platform: LinuxAmd64},
	})
	require.NoError(t, err)
	env.db.DevBuild.Query().OnlyX(ctx).Update().SetCreatedAt(time.Now().Add(-time.Minute)).ExecX(ctx)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Errorf("unexpected Tekton request: %s", r.URL)
	}))
	defer server.Close()
	env.service.dashboardAPIURL = server.URL
	env.service.reconcilerSince = time.Hour
	env.service.Reconcile(ctx)
	require.Zero(t, env.events())
}

func annotatedRun(row *ent.DevBuild, arch, id string) tknv1.PipelineRun {
	pr := reconcileTestPipelineRun(arch, row.CreatedAt)
	pr.Labels = map[string]string{"triggers.tekton.dev/triggers-eventid": id, "triggers.tekton.dev/eventlistener": "tibuild"}
	pr.Annotations = map[string]string{
		"tekton.dev/ce-context":            fmt.Sprintf(`{"source":"tibuild.pingcap.net/api/v2/builds/dev/%d","subject":"%d"}`, row.ID, row.ID),
		"tibuild.pingcap.net/git-repo":     "https://github.com/" + row.GithubRepo + ".git",
		"tibuild.pingcap.net/git-revision": row.GitHash,
		"tibuild.pingcap.net/platform":     "linux/" + arch,
	}
	pr.Spec.Params = append(pr.Spec.Params, tknv1.Param{Name: "git-revision", Value: *tknv1.NewStructuredValues(row.GitHash)})
	pr.Status.Conditions[0].Status = "True"
	pr.Status.Conditions[0].Reason = "Completed"
	end := metav1.NewTime(row.CreatedAt.Add(time.Second))
	pr.Status.CompletionTime = &end
	return pr
}

func TestEventRecoveryEligibility(t *testing.T) {
	b := &ent.DevBuild{PipelineEngine: tektonEngine, GithubRepo: "pingcap/tidb", GitHash: allowlistTestSHA, Platform: "linux", CreatedAt: time.Now()}
	require.False(t, needsEventRecovery(b), "dispatch may still be saving receipts")
	b.CreatedAt = time.Now().Add(-eventRecoveryDelay)
	require.True(t, needsEventRecovery(b))
	b.TektonStatus.TriggersEventIds = []string{"amd"}
	require.True(t, needsEventRecovery(b), "the second event can arrive later")
	b.Platform = "all"
	require.False(t, needsEventRecovery(b), "one event covers all four platforms")
}

func TestReconcileRecoversEventIDsAfterRestart(t *testing.T) {
	ctx := t.Context()
	db := serverlessTestDB(t)
	create := func(platform string) *ent.DevBuild {
		return db.DevBuild.Create().SetPlatform(platform).SetGithubRepo("pingcap/tidb").
			SetGitHash(allowlistTestSHA).SetCreatedAt(time.Now().Add(-time.Minute)).SaveX(ctx)
	}
	row, other := create("linux"), create(LinuxAmd64)
	amd, arm := annotatedRun(row, "amd64", "amd"), annotatedRun(row, "arm64", "arm")
	amd.Status.Conditions[0].Reason = "CustomSuccess" // Only the condition determines success.
	amd.Status.Results = []tknv1.PipelineRunResult{
		{Name: "printed-version", Value: *tknv1.NewStructuredValues("v1")},
		{Name: "pushed-binaries", Value: *tknv1.NewStructuredValues("oci: {repo: test/package, tag: amd}")},
	}
	arm.Status.Results = []tknv1.PipelineRunResult{
		{Name: "pushed-images", Value: *tknv1.NewStructuredValues("images: [{repo: test/image, tag: arm}]")},
	}
	sibling := annotatedRun(other, "amd64", "other")
	unrequested := annotatedRun(other, "arm64", "wrong-platform")
	sibling.Status.Conditions[0].Status = "Unknown"
	sibling.Status.Conditions[0].Reason = "Running"
	sibling.Status.CompletionTime = nil
	var scans atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		selector := r.URL.Query().Get("labelSelector")
		if selector == "triggers.tekton.dev/eventlistener=tibuild" {
			if r.URL.Path != "/apis/tekton.dev/v1/namespaces/ee-cd/pipelineruns/" || r.Header.Get("Accept") != "application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1" {
				t.Errorf("unexpected metadata request: %s %s", r.URL, r.Header.Get("Accept"))
			}
			items := []metav1.PartialObjectMetadata{{ObjectMeta: amd.ObjectMeta}, {ObjectMeta: sibling.ObjectMeta}, {ObjectMeta: unrequested.ObjectMeta}}
			switch scans.Add(1) {
			case 1:
				http.Error(w, "temporarily unavailable", http.StatusServiceUnavailable)
				return
			case 2:
				for _, id := range []string{"conflict-a", "conflict-b"} {
					items = append(items, metav1.PartialObjectMetadata{ObjectMeta: annotatedRun(row, "arm64", id).ObjectMeta})
				}
			case 3:
				items = append(items, metav1.PartialObjectMetadata{ObjectMeta: arm.ObjectMeta})
			}
			_ = json.NewEncoder(w).Encode(metav1.PartialObjectMetadataList{Items: items})
			return
		}
		// Tekton has pruned the first run by the time the second is visible.
		if scans.Load() >= 3 && selector == eventIDLabel+"=amd" {
			_ = json.NewEncoder(w).Encode(tknv1.PipelineRunList{})
			return
		}
		for _, run := range []tknv1.PipelineRun{amd, arm, sibling} {
			if selector == "triggers.tekton.dev/triggers-eventid="+run.Labels["triggers.tekton.dev/triggers-eventid"] {
				_ = json.NewEncoder(w).Encode(tknv1.PipelineRunList{Items: []tknv1.PipelineRun{run}})
				return
			}
		}
		t.Errorf("unexpected query: %s", r.URL)
	}))
	defer server.Close()
	logger := zerolog.Nop()
	s := devbuildsrvc{dbClient: db, logger: &logger, httpClient: server.Client(), dashboardAPIURL: server.URL, reconcilerSince: time.Hour}
	s.Reconcile(ctx)
	require.Equal(t, "PENDING", db.DevBuild.GetX(ctx, row.ID).Status)
	s.Reconcile(ctx)
	partial := db.DevBuild.GetX(ctx, row.ID)
	require.Equal(t, "PROCESSING", partial.Status)
	require.Equal(t, []string{"amd"}, partial.TektonStatus.TriggersEventIds)
	require.True(t, partial.TektonStatus.Pipelines[0].Condition.IsTrue())
	require.Equal(t, "CustomSuccess", partial.TektonStatus.Pipelines[0].Condition.Reason)
	require.Equal(t, []string{"other"}, db.DevBuild.GetX(ctx, other.ID).TektonStatus.TriggersEventIds)
	s.Reconcile(ctx)
	saved := db.DevBuild.GetX(ctx, row.ID)
	require.Equal(t, "SUCCESS", saved.Status)
	require.Equal(t, []string{"amd", "arm"}, saved.TektonStatus.TriggersEventIds)
	require.Len(t, saved.TektonStatus.Pipelines, 2)
	require.Equal(t, allowlistTestSHA, saved.BuildReport.GitHash)
	require.Equal(t, "v1", saved.BuildReport.PrintedVersion)
	require.Len(t, saved.BuildReport.Binaries, 1)
	require.Equal(t, "amd", saved.BuildReport.Binaries[0].Tag)
	require.Equal(t, []schema.ImageArtifact{{Platform: LinuxArm64, URL: "test/image:arm"}}, saved.BuildReport.Images)
	require.False(t, saved.PipelineEndAt.IsZero())
	s.Reconcile(ctx)
	require.EqualValues(t, 3, scans.Load(), "one metadata request per cycle, none after all receipts are known")
}

func TestReconcileHistoricalPipelineStatus(t *testing.T) {
	// The first run has already been pruned and only its old JSON remains.
	for _, tc := range []struct{ status, want string }{
		{"Succeeded", "SUCCESS"}, {"Completed", "SUCCESS"}, {"True", "SUCCESS"},
		{"Failed", "FAILURE"}, {"PipelineRunTimeout", "FAILURE"}, {"False", "FAILURE"},
		{"Running", "PROCESSING"}, {"Unrecognized", "PROCESSING"},
	} {
		t.Run(tc.status, func(t *testing.T) {
			row := &ent.DevBuild{Platform: "linux"}
			old := fmt.Sprintf(`{"pipelines":[{"name":"old","platform":"linux/amd64","status":%q}]}`, tc.status)
			require.NoError(t, json.Unmarshal([]byte(old), &row.TektonStatus))
			arm := annotatedRun(row, "arm64", "arm")
			arm.Status.Conditions[0].Reason = "Succeeded"
			row.TektonStatus = buildTektonStatus([]tknv1.PipelineRun{arm}, row.TektonStatus, "")
			require.Equal(t, tc.want, determineBuildStatus(row, row.TektonStatus.Pipelines))

			api := transformTektonStatus(row.TektonStatus)
			card := buildNotificationInfo(row)
			for i, display := range []string{tc.status, "Succeeded"} {
				require.Equal(t, display, string(api.Pipelines[i].Status))
				require.Equal(t, display, card.PipelineRuns[i].Status)
			}
		})
	}
}

func TestEventRecoveryMatchesContext(t *testing.T) {
	row := &ent.DevBuild{ID: 42, GithubRepo: "pingcap/tidb", GitHash: allowlistTestSHA, Platform: LinuxAmd64}
	candidates := map[string]*ent.DevBuild{"42": row}
	run := annotatedRun(row, "amd64", "event")
	require.Same(t, row, matchBuildContext(&run.ObjectMeta, candidates))
	for _, change := range []func(*metav1.ObjectMeta){
		func(m *metav1.ObjectMeta) { m.Namespace = "other" },
		func(m *metav1.ObjectMeta) { m.Labels["triggers.tekton.dev/eventlistener"] = "github" },
		func(m *metav1.ObjectMeta) { delete(m.Annotations, "tekton.dev/ce-context") },
		func(m *metav1.ObjectMeta) {
			m.Annotations["tekton.dev/ce-context"] = `{"source":"unrelated","subject":"42"}`
		},
		func(m *metav1.ObjectMeta) {
			m.Annotations["tekton.dev/ce-context"] = `{"source":"tibuild.pingcap.net/api/v2/builds/hotfix/42","subject":"42"}`
		},
		func(m *metav1.ObjectMeta) {
			m.Annotations["tekton.dev/ce-context"] = `{"source":"tibuild.pingcap.net/api/v2/builds/dev/43","subject":"42"}`
		},
		func(m *metav1.ObjectMeta) {
			m.Annotations["tekton.dev/ce-context"] = `{"source":"tibuild.pingcap.net/api/v2/devbuilds/42","subject":"42"}`
		},
		func(m *metav1.ObjectMeta) { m.Annotations["tibuild.pingcap.net/git-revision"] = "other" },
		func(m *metav1.ObjectMeta) {
			m.Annotations["tibuild.pingcap.net/git-repo"] = "https://github.com/other/repo.git"
		},
	} {
		m := run.ObjectMeta.DeepCopy()
		change(m)
		require.Nil(t, matchBuildContext(m, candidates))
	}
	row.GitRef = "tag/v1.0.0"
	run.Annotations["tibuild.pingcap.net/git-revision"] = "v1.0.0"
	require.Same(t, row, matchBuildContext(&run.ObjectMeta, candidates))
}

func TestEventIDSharedAcrossPipelineRuns(t *testing.T) {
	row := &ent.DevBuild{ID: 42, CreatedAt: time.Now(), GithubRepo: "pingcap/tidb", GitHash: allowlistTestSHA, Platform: "all"}
	var runs []tknv1.PipelineRun
	var metadata metav1.PartialObjectMetadataList
	for _, platform := range []string{LinuxAmd64, LinuxArm64, DarwinAmd64, DarwinArm64} {
		os, arch, _ := strings.Cut(platform, "/")
		run := annotatedRun(row, arch, "shared")
		run.Name = os + "-" + arch
		run.Spec.Params[0].Value = *tknv1.NewStructuredValues(os)
		run.Annotations["tibuild.pingcap.net/platform"] = platform
		metadata.Items = append(metadata.Items, metav1.PartialObjectMetadata{ObjectMeta: run.ObjectMeta})
		runs = append(runs, run)
	}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_ = json.NewEncoder(w).Encode(metadata)
	}))
	defer server.Close()
	s := devbuildsrvc{httpClient: server.Client(), dashboardAPIURL: server.URL}
	index, err := s.discoverEventIDs(t.Context(), map[string]*ent.DevBuild{"42": row})
	require.NoError(t, err)
	require.Equal(t, []string{"shared"}, index.forBuild(row))
	index[runKey{row.ID, DarwinArm64}] = "unexpected"
	require.Empty(t, index.forBuild(row), "an all-platform build cannot have two event IDs")
	status := buildTektonStatus(runs, schema.TektonStatus{}, "")
	require.Equal(t, "SUCCESS", determineBuildStatus(row, status.Pipelines))
	require.Equal(t, []string{"shared"}, status.TriggersEventIds)
	require.Len(t, status.Pipelines, 4)
	require.Equal(t, status, buildTektonStatus(runs, status, ""))
}
