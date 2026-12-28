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
	require.NoError(t, s.updateBuildFromPipelineRuns(ctx, row, []tknv1.PipelineRun{annotatedRun(row, "amd64", "late")}))
	require.Equal(t, current, db.DevBuild.GetX(ctx, row.ID).TektonStatus)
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
	require.Equal(t, []string{"other"}, db.DevBuild.GetX(ctx, other.ID).TektonStatus.TriggersEventIds)
	s.Reconcile(ctx)
	saved := db.DevBuild.GetX(ctx, row.ID)
	require.Equal(t, "SUCCESS", saved.Status)
	require.Equal(t, []string{"amd", "arm"}, saved.TektonStatus.TriggersEventIds)
	require.Len(t, saved.TektonStatus.Pipelines, 2)
	require.Equal(t, allowlistTestSHA, saved.BuildReport.GitHash)
	require.False(t, saved.PipelineEndAt.IsZero())
	s.Reconcile(ctx)
	require.EqualValues(t, 3, scans.Load(), "one metadata request per cycle, none after all receipts are known")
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
	require.Equal(t, "SUCCESS", determineBuildStatus(row, runs))
	status := buildTektonStatus(runs, schema.TektonStatus{}, "")
	require.Equal(t, []string{"shared"}, status.TriggersEventIds)
	require.Len(t, status.Pipelines, 4)
	require.Equal(t, status, buildTektonStatus(runs, status, ""))
}
