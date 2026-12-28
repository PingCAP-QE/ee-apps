package impl

import (
	"context"
	"database/sql/driver"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"

	"github.com/rs/zerolog"
	"github.com/stretchr/testify/require"
	tknv1 "github.com/tektoncd/pipeline/pkg/apis/pipeline/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	"github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/database/schema"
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
	got, err := s.saveEventIDs(request, row.ID, []string{"accepted"}, false)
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
	current := schema.TektonStatus{TriggersEventIds: []string{"original"}, Pipelines: []schema.TektonPipeline{{Name: "running"}}}
	// Keep the timestamp identical to exercise the extra guard on a stale read.
	row.Update().SetUpdatedAt(row.UpdatedAt).SetTektonStatus(current).ExecX(ctx)
	saved, err := s.saveEventIDs(ctx, row.ID, []string{"late"}, false)
	require.NoError(t, err)
	require.Equal(t, current, saved.TektonStatus)
	require.NoError(t, s.updateBuildFromPipelineRuns(ctx, row, []tknv1.PipelineRun{labeledRun(row, "amd64", "late")}))
	require.Equal(t, current, db.DevBuild.GetX(ctx, row.ID).TektonStatus)
}

func labeledRun(row *ent.DevBuild, arch, id string) tknv1.PipelineRun {
	pr := reconcileTestPipelineRun(arch, row.CreatedAt)
	pr.Labels = map[string]string{buildIDLabel: fmt.Sprint(row.ID), eventIDLabel: id, "triggers.tekton.dev/eventlistener": "tibuild"}
	pr.Spec.Params = append(pr.Spec.Params, tknv1.Param{Name: "git-revision", Value: *tknv1.NewStructuredValues(row.GitHash)})
	pr.Status.Conditions[0].Status = "True"
	pr.Status.Conditions[0].Reason = "Completed"
	end := metav1.NewTime(row.CreatedAt.Add(time.Second))
	pr.Status.CompletionTime = &end
	return pr
}

func TestReconcileRecoversEventIDsAfterRestart(t *testing.T) {
	ctx := t.Context()
	db := serverlessTestDB(t)
	row := db.DevBuild.Create().SetPlatform("linux").SetGitHash(allowlistTestSHA).SaveX(ctx)
	var calls atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		want := fmt.Sprintf("tibuild.pingcap.net/build-id=%d,triggers.tekton.dev/eventlistener=tibuild", row.ID)
		if r.URL.Path != "/apis/tekton.dev/v1/namespaces/ee-cd/pipelineruns/" || r.URL.Query().Get("labelSelector") != want {
			t.Errorf("unexpected query: %s", r.URL)
		}
		runs := []tknv1.PipelineRun{labeledRun(row, "amd64", "amd")}
		switch calls.Add(1) {
		case 1:
			http.Error(w, "temporarily unavailable", http.StatusServiceUnavailable)
			return
		case 3:
			runs = append(runs, labeledRun(row, "arm64", "arm"))
		}
		_ = json.NewEncoder(w).Encode(tknv1.PipelineRunList{Items: runs})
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
	s.Reconcile(ctx)
	saved := db.DevBuild.GetX(ctx, row.ID)
	require.Equal(t, "SUCCESS", saved.Status)
	require.Equal(t, []string{"amd", "arm"}, saved.TektonStatus.TriggersEventIds)
	require.Len(t, saved.TektonStatus.Pipelines, 2)
	require.Equal(t, allowlistTestSHA, saved.BuildReport.GitHash)
	require.False(t, saved.PipelineEndAt.IsZero())
	s.Reconcile(ctx)
	require.EqualValues(t, 3, calls.Load())
}

func TestReconcileMixedTemplateVersions(t *testing.T) {
	ctx := t.Context()
	db := serverlessTestDB(t)
	row := db.DevBuild.Create().SetPlatform("linux").SetGitHash(allowlistTestSHA).
		SetTektonStatus(schema.TektonStatus{TriggersEventIds: []string{"old", "new"}}).SaveX(ctx)
	var calls atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		var runs []tknv1.PipelineRun
		switch r.URL.Query().Get("labelSelector") {
		case fmt.Sprintf("%s=%d,triggers.tekton.dev/eventlistener=tibuild", buildIDLabel, row.ID):
			runs = append(runs, labeledRun(row, "amd64", "new"))
		case eventIDLabel + "=old":
			old := labeledRun(row, "arm64", "old")
			old.Labels[buildIDLabel] = ""
			other := labeledRun(row, "other", "old")
			other.Labels[buildIDLabel] = fmt.Sprint(row.ID + 1)
			runs = append(runs, old, other)
		default:
			t.Errorf("unexpected query: %s", r.URL)
		}
		_ = json.NewEncoder(w).Encode(tknv1.PipelineRunList{Items: runs})
	}))
	defer server.Close()
	logger := zerolog.Nop()
	s := devbuildsrvc{dbClient: db, logger: &logger, httpClient: server.Client(), dashboardAPIURL: server.URL, reconcilerSince: time.Hour}
	s.Reconcile(ctx)
	require.EqualValues(t, 2, calls.Load())
	saved := db.DevBuild.GetX(ctx, row.ID)
	require.Equal(t, "SUCCESS", saved.Status)
	require.Len(t, saved.TektonStatus.Pipelines, 2)
	require.Equal(t, row.TektonStatus.TriggersEventIds, saved.TektonStatus.TriggersEventIds)
}

func TestEventIDSharedAcrossPipelineRuns(t *testing.T) {
	row := &ent.DevBuild{ID: 42, CreatedAt: time.Now(), GitHash: allowlistTestSHA}
	runs := []tknv1.PipelineRun{labeledRun(row, "amd64", "shared"), labeledRun(row, "arm64", "shared")}
	status := buildTektonStatus(runs, schema.TektonStatus{}, "")
	require.Equal(t, []string{"shared"}, status.TriggersEventIds)
	require.Len(t, status.Pipelines, 2)
	require.Equal(t, status, buildTektonStatus(runs, status, ""))
}
