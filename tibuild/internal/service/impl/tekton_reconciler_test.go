package impl

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"

	"github.com/PingCAP-QE/ee-apps/tibuild/internal/database/schema"
	"github.com/rs/zerolog"
	"github.com/stretchr/testify/require"
	tknv1 "github.com/tektoncd/pipeline/pkg/apis/pipeline/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	knative "knative.dev/pkg/apis"
)

func TestQueryPipelineRunsRequiresAPIURL(t *testing.T) {
	s := &devbuildsrvc{}
	_, err := s.listPipelineRuns(context.Background(), "", eventIDLabel+"=test-event")
	require.ErrorContains(t, err, "tekton api url is not configured")
}

func TestReconcileUsesSeparateAPIAndViewURLs(t *testing.T) {
	db := serverlessTestDB(t)
	ctx := context.Background()

	build, err := db.DevBuild.Create().
		SetProduct("tidb").
		SetPlatform(LinuxAmd64).
		SetVersion("v99.0.0").
		SetGitHash(serverlessTestSHA).
		SetStatus("PROCESSING").
		SetTektonStatus(schema.TektonStatus{TriggersEventIds: []string{"test-event"}}).
		Save(ctx)
	require.NoError(t, err)

	var apiRequests, viewRequests int
	apiServer := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		apiRequests++
		require.Equal(t, "/apis/tekton.dev/v1/namespaces/ee-cd/pipelineruns/", r.URL.Path)

		var pr tknv1.PipelineRun
		pr.Labels = map[string]string{buildIDLabel: fmt.Sprint(build.ID), eventIDLabel: "test-event"}
		pr.Name = "test-pipeline"
		pr.Namespace = "ee-cd"
		pr.Spec.Params = tknv1.Params{
			{Name: "os", Value: *tknv1.NewStructuredValues("linux")},
			{Name: "arch", Value: *tknv1.NewStructuredValues("amd64")},
		}
		pr.Status.Conditions = append(pr.Status.Conditions, knative.Condition{Type: knative.ConditionSucceeded, Status: "True"})

		w.Header().Set("Content-Type", "application/json")
		require.NoError(t, json.NewEncoder(w).Encode(tknv1.PipelineRunList{Items: []tknv1.PipelineRun{pr}}))
	}))
	defer apiServer.Close()

	viewServer := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		viewRequests++
		http.NotFound(w, r)
	}))
	defer viewServer.Close()

	logger := zerolog.Nop()
	s := &devbuildsrvc{
		dbClient:         db,
		logger:           &logger,
		dashboardAPIURL:  apiServer.URL,
		dashboardViewURL: viewServer.URL,
		httpClient:       apiServer.Client(),
		reconcilerSince:  time.Hour,
	}
	s.Reconcile(ctx)

	require.Equal(t, 1, apiRequests, "the reconciler must query the API URL once")
	require.Equal(t, 0, viewRequests, "the reconciler must never query the view URL")

	updated, err := db.DevBuild.Get(ctx, build.ID)
	require.NoError(t, err)
	require.Len(t, updated.TektonStatus.Pipelines, 1)
	require.Equal(t,
		viewServer.URL+"/#/namespaces/ee-cd/pipelineruns/test-pipeline",
		updated.TektonStatus.Pipelines[0].URL)
}

func TestReconcileContinuesTrackingRunsAfterBuildFails(t *testing.T) {
	for _, tc := range []struct {
		name                   string
		firstRunPruned         bool
		remainingRunSucceeds   bool
		wantRemainingRunStatus string
	}{
		{name: "both runs fail", wantRemainingRunStatus: "Failed"},
		{
			name:           "the failed run is pruned before the remaining run succeeds",
			firstRunPruned: true, remainingRunSucceeds: true, wantRemainingRunStatus: "Succeeded",
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			db := serverlessTestDB(t)
			ctx := context.Background()
			start := time.Now().Truncate(time.Second).Add(-5 * time.Minute)
			arm64End := metav1.NewTime(start.Add(2 * time.Minute))
			amd64End := metav1.NewTime(start.Add(3 * time.Minute))
			build, err := db.DevBuild.Create().
				SetProduct("tidb-cse").
				SetPlatform("linux").
				SetCreatedAt(start).
				SetStatus("PROCESSING").
				SetTektonStatus(schema.TektonStatus{TriggersEventIds: []string{"amd64-event", "arm64-event"}}).
				Save(ctx)
			require.NoError(t, err)

			var lastRunFinished atomic.Bool
			var requests atomic.Int32
			apiServer := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path == "/apis/tekton.dev/v1/namespaces/ee-cd/pipelineruns/" {
					_ = json.NewEncoder(w).Encode(tknv1.PipelineRunList{})
					return
				}
				requests.Add(1)
				items := []tknv1.PipelineRun{}
				switch r.URL.Query().Get("labelSelector") {
				case "triggers.tekton.dev/triggers-eventid=arm64-event":
					if !lastRunFinished.Load() || !tc.firstRunPruned {
						pr := reconcileTestPipelineRun("arm64", start)
						pr.Status.CompletionTime = &arm64End
						pr.Status.Conditions[0].Status = "False"
						pr.Status.Conditions[0].Reason = "Failed"
						items = append(items, pr)
					}
				case "triggers.tekton.dev/triggers-eventid=amd64-event":
					pr := reconcileTestPipelineRun("amd64", start)
					if lastRunFinished.Load() {
						pr.Status.CompletionTime = &amd64End
						pr.Status.Conditions[0].Status = "False"
						pr.Status.Conditions[0].Reason = tc.wantRemainingRunStatus
						if tc.remainingRunSucceeds {
							pr.Status.Conditions[0].Status = "True"
						}
					}
					items = append(items, pr)
				default:
					http.Error(w, "unexpected event selector", http.StatusBadRequest)
					return
				}
				w.Header().Set("Content-Type", "application/json")
				_ = json.NewEncoder(w).Encode(tknv1.PipelineRunList{Items: items})
			}))
			defer apiServer.Close()

			logger := zerolog.Nop()
			s := &devbuildsrvc{
				dbClient: db, logger: &logger, dashboardAPIURL: apiServer.URL,
				httpClient: apiServer.Client(), reconcilerSince: time.Hour,
			}
			s.Reconcile(ctx)
			require.EqualValues(t, 2, requests.Load())

			first, err := db.DevBuild.Get(ctx, build.ID)
			require.NoError(t, err)
			require.Equal(t, "FAILURE", first.Status)
			require.Len(t, first.TektonStatus.Pipelines, 2)
			require.Equal(t, "Running", first.TektonStatus.Pipelines[0].Status)
			require.Equal(t, "Failed", first.TektonStatus.Pipelines[1].Status)
			require.True(t, first.PipelineEndAt.IsZero(), "the build still has a running PipelineRun")

			// An existing record may already carry the earlier end time from the old reconciler.
			if tc.firstRunPruned {
				err = db.DevBuild.UpdateOneID(build.ID).SetPipelineEndAt(arm64End.Time).Exec(ctx)
				require.NoError(t, err)
			}
			lastRunFinished.Store(true)
			s.Reconcile(ctx)

			finished, err := db.DevBuild.Get(ctx, build.ID)
			require.NoError(t, err)
			require.Equal(t, "FAILURE", finished.Status)
			require.Len(t, finished.TektonStatus.Pipelines, 2)
			require.Equal(t, tc.wantRemainingRunStatus, finished.TektonStatus.Pipelines[0].Status)
			require.Equal(t, "Failed", finished.TektonStatus.Pipelines[1].Status)
			require.True(t, amd64End.Time.Equal(finished.PipelineEndAt))
			require.EqualValues(t, 4, requests.Load())

			s.Reconcile(ctx)
			require.EqualValues(t, 4, requests.Load(), "a failed build with only finished runs should no longer be polled")
		})
	}
}

func reconcileTestPipelineRun(arch string, start time.Time) tknv1.PipelineRun {
	var pr tknv1.PipelineRun
	pr.Name = "test-" + arch
	pr.Namespace = "ee-cd"
	pr.Spec.Params = tknv1.Params{
		{Name: "os", Value: *tknv1.NewStructuredValues("linux")},
		{Name: "arch", Value: *tknv1.NewStructuredValues(arch)},
	}
	pr.Status.StartTime = &metav1.Time{Time: start}
	pr.Status.Conditions = append(pr.Status.Conditions, knative.Condition{
		Type: knative.ConditionSucceeded, Status: "Unknown", Reason: "Running",
	})
	return pr
}
