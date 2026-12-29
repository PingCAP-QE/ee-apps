package impl

import (
	"context"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"testing"

	cloudevents "github.com/cloudevents/sdk-go/v2"
	tknv1 "github.com/tektoncd/pipeline/pkg/apis/pipeline/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	"github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/database/schema"
	"github.com/rs/zerolog"
	"github.com/stretchr/testify/require"
)

func TestNewDevBuildCloudEvent_PluginGitRef(t *testing.T) {
	s := &devbuildsrvc{}
	record := &ent.DevBuild{
		ID:           1,
		CreatedBy:    "test@pingcap.com",
		Product:      "tidb",
		Edition:      "community",
		GithubRepo:   "pingcap/tidb",
		GitRef:       "branch/master",
		PluginGitRef: "release-8.5.4",
	}

	event, err := s.newDevBuildCloudEvent(record, LinuxAmd64, gitRefInfo{Ref: "refs/heads/master", SHA: "0123456789abcdef0123456789abcdef01234567"})
	require.NoError(t, err)
	require.Equal(t, "release-8.5.4", event.Extensions()["paramplugingitref"])
}

func TestNewDevBuildCloudEvent_PluginGitRefEmpty(t *testing.T) {
	s := &devbuildsrvc{}
	record := &ent.DevBuild{
		ID:           1,
		CreatedBy:    "test@pingcap.com",
		Product:      "tidb",
		Edition:      "community",
		GithubRepo:   "pingcap/tidb",
		GitRef:       "branch/master",
		PluginGitRef: "",
	}

	event, err := s.newDevBuildCloudEvent(record, LinuxAmd64, gitRefInfo{Ref: "refs/heads/master", SHA: "0123456789abcdef0123456789abcdef01234567"})
	require.NoError(t, err)
	_, ok := event.Extensions()["paramplugingitref"]
	require.False(t, ok)
}

func TestOciArtifactToBinArtifacts_Platform(t *testing.T) {
	// binaries carry the platform of the pipeline run that produced them
	bins := ociArtifactToBinArtifacts("devbuild/1", "v8.5.5-20260127-69f3866",
		[]string{"pd-linux-amd64.tar.gz", "pd-linux-amd64.tar.gz.sha256"}, "linux/amd64")
	require.Len(t, bins, 1)
	require.NotNil(t, bins[0].Platform)
	require.Equal(t, "linux/amd64", *bins[0].Platform)
	require.NotNil(t, bins[0].Sha256OCIFile)

	// empty platform stays nil (no platform reported)
	bins = ociArtifactToBinArtifacts("devbuild/1", "v8.5.5-20260127-69f3866",
		[]string{"pd-linux-amd64.tar.gz"}, "")
	require.Len(t, bins, 1)
	require.Nil(t, bins[0].Platform)
}

func TestExtractArtifactsFromResults_MultiArch(t *testing.T) {
	results := []tknv1.PipelineRunResult{
		{
			Name: "pushed-images",
			Value: tknv1.ParamValue{
				Type:      tknv1.ParamTypeString,
				StringVal: "images:\n  - repo: us-docker.pkg.dev/pingcap-testing-account/hotfix/pingcap/tidb/images/tidb-server\n    tag: v8.5.7-20260819-5bc0f93_linux_amd64\n    multi_arch_tags:\n      - v8.5.7-20260819-5bc0f93\n  - repo: us-docker.pkg.dev/pingcap-testing-account/hotfix/pingcap/tidb/images/br\n    tag: v8.5.7-20260819-5bc0f93_linux_amd64\n    multi_arch_tags:\n      - v8.5.7-20260819-5bc0f93\n",
			},
		},
	}
	params := tknv1.Params{
		{Name: "os", Value: tknv1.ParamValue{Type: tknv1.ParamTypeString, StringVal: "linux"}},
		{Name: "arch", Value: tknv1.ParamValue{Type: tknv1.ParamTypeString, StringVal: "amd64"}},
	}

	ociArtifacts, images := extractArtifactsFromResults(results, params)
	require.Empty(t, ociArtifacts)
	require.Len(t, images, 4)

	require.Equal(t, "linux/amd64", images[0].Platform)
	require.Equal(t, "us-docker.pkg.dev/pingcap-testing-account/hotfix/pingcap/tidb/images/tidb-server:v8.5.7-20260819-5bc0f93_linux_amd64", images[0].URL)

	require.Equal(t, "multi-arch", images[1].Platform)
	require.Equal(t, "us-docker.pkg.dev/pingcap-testing-account/hotfix/pingcap/tidb/images/tidb-server:v8.5.7-20260819-5bc0f93", images[1].URL)

	require.Equal(t, "linux/amd64", images[2].Platform)
	require.Equal(t, "us-docker.pkg.dev/pingcap-testing-account/hotfix/pingcap/tidb/images/br:v8.5.7-20260819-5bc0f93_linux_amd64", images[2].URL)

	require.Equal(t, "multi-arch", images[3].Platform)
	require.Equal(t, "us-docker.pkg.dev/pingcap-testing-account/hotfix/pingcap/tidb/images/br:v8.5.7-20260819-5bc0f93", images[3].URL)
}

func buildBuildReport(runs []tknv1.PipelineRun) *schema.BuildReport {
	status := buildTektonStatus(runs, schema.TektonStatus{}, "")
	report := buildReportFromPipelines(schema.BuildReport{}, status.Pipelines, runs)
	return &report
}

func TestBuildBuildReport_MultiArch(t *testing.T) {
	pr := tknv1.PipelineRun{
		ObjectMeta: metav1.ObjectMeta{Name: "bp-tidb-release-linux-amd64-4hkrr"},
		Spec: tknv1.PipelineRunSpec{
			Params: tknv1.Params{
				{Name: "os", Value: tknv1.ParamValue{Type: tknv1.ParamTypeString, StringVal: "linux"}},
				{Name: "arch", Value: tknv1.ParamValue{Type: tknv1.ParamTypeString, StringVal: "amd64"}},
			},
		},
		Status: tknv1.PipelineRunStatus{
			PipelineRunStatusFields: tknv1.PipelineRunStatusFields{
				Results: []tknv1.PipelineRunResult{
					{
						Name: "pushed-images",
						Value: tknv1.ParamValue{
							Type:      tknv1.ParamTypeString,
							StringVal: "images:\n  - repo: us-docker.pkg.dev/pingcap-testing-account/hotfix/pingcap/tidb/images/tidb-server\n    tag: v8.5.7-20260819-5bc0f93_linux_amd64\n    multi_arch_tags:\n      - v8.5.7-20260819-5bc0f93\n",
						},
					},
				},
			},
		},
	}

	report := buildBuildReport([]tknv1.PipelineRun{pr})
	require.NotNil(t, report)
	require.Len(t, report.Images, 2)
	require.Equal(t, "linux/amd64", report.Images[1].Platform)
	require.Equal(t, "multi-arch", report.Images[0].Platform)
	require.Equal(t, "us-docker.pkg.dev/pingcap-testing-account/hotfix/pingcap/tidb/images/tidb-server:v8.5.7-20260819-5bc0f93", report.Images[0].URL)
}

func TestBuildBuildReport_MultiArchDedup(t *testing.T) {
	// Both pipelines report the same multi-arch tags -> deduped in the report.
	makePR := func(name, arch string) tknv1.PipelineRun {
		return tknv1.PipelineRun{
			ObjectMeta: metav1.ObjectMeta{Name: name},
			Spec: tknv1.PipelineRunSpec{
				Params: tknv1.Params{
					{Name: "os", Value: tknv1.ParamValue{Type: tknv1.ParamTypeString, StringVal: "linux"}},
					{Name: "arch", Value: tknv1.ParamValue{Type: tknv1.ParamTypeString, StringVal: arch}},
				},
			},
			Status: tknv1.PipelineRunStatus{
				PipelineRunStatusFields: tknv1.PipelineRunStatusFields{
					Results: []tknv1.PipelineRunResult{
						{
							Name: "pushed-images",
							Value: tknv1.ParamValue{
								Type:      tknv1.ParamTypeString,
								StringVal: "images:\n  - repo: us-docker.pkg.dev/pingcap-testing-account/hotfix/pingcap/tidb/images/tidb-server\n    tag: v8.5.7-20260819-5bc0f93_linux_" + arch + "\n    multi_arch_tags:\n      - v8.5.7-20260819-5bc0f93\n",
							},
						},
					},
				},
			},
		}
	}

	report := buildBuildReport([]tknv1.PipelineRun{makePR("bp-tidb-release-linux-amd64-aaa", "amd64"), makePR("bp-tidb-release-linux-arm64-bbb", "arm64")})
	require.NotNil(t, report)
	require.Len(t, report.Images, 3) // amd64 + arm64 + one multi-arch (deduped)
	platforms := []string{}
	for _, img := range report.Images {
		platforms = append(platforms, img.Platform)
	}
	require.ElementsMatch(t, []string{"linux/amd64", "linux/arm64", "multi-arch"}, platforms)
	var multiArch []schema.ImageArtifact
	for _, img := range report.Images {
		if img.Platform == "multi-arch" {
			multiArch = append(multiArch, img)
		}
	}
	require.Len(t, multiArch, 1)
	require.Equal(t, "us-docker.pkg.dev/pingcap-testing-account/hotfix/pingcap/tidb/images/tidb-server:v8.5.7-20260819-5bc0f93", multiArch[0].URL)
}

func TestNewDevBuildCloudEvent_RefKinds(t *testing.T) {
	const sha = "0123456789abcdef0123456789abcdef01234567"

	tests := []struct {
		name     string
		gitRef   string
		info     gitRefInfo
		wantType string
		wantData []string
	}{
		{
			name:     "branch",
			gitRef:   "branch/master",
			info:     gitRefInfo{Ref: "refs/heads/master", SHA: sha},
			wantType: ceTypeFakeGHPushDevBuild,
			wantData: []string{`"ref":"refs/heads/master"`, `"after":"` + sha + `"`},
		},
		{
			name:     "tag",
			gitRef:   "tag/v9.0.0",
			info:     gitRefInfo{Ref: "refs/tags/v9.0.0", SHA: sha},
			wantType: ceTypeFakeGHCreateDevBuild,
			wantData: []string{`"ref":"v9.0.0"`, `"ref_type":"tag"`},
		},
		{
			name:     "pull",
			gitRef:   "pull/42",
			info:     gitRefInfo{Ref: "refs/heads/main", SHA: sha, BaseRef: "main"},
			wantType: ceTypeFakeGHPrDevBuild,
			wantData: []string{`"number":42`, `"head":{"sha":"` + sha + `"`, `"base":{"ref":"main"`},
		},
		{
			name:     "commit",
			gitRef:   "commit/" + sha,
			info:     gitRefInfo{Ref: sha, SHA: sha},
			wantType: ceTypeFakeGHPushDevBuild,
			wantData: []string{`"ref":"` + sha + `"`, `"after":"` + sha + `"`},
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			s := &devbuildsrvc{}
			record := &ent.DevBuild{
				ID:         7,
				CreatedBy:  "test@pingcap.com",
				Product:    "pd",
				Edition:    "community",
				GithubRepo: "pingcap/pd",
				GitRef:     tt.gitRef,
			}

			event, err := s.newDevBuildCloudEvent(record, LinuxAmd64, tt.info)
			require.NoError(t, err)
			require.Equal(t, tt.wantType, event.Type())
			for _, want := range tt.wantData {
				require.Contains(t, string(event.Data()), want)
			}
			require.Equal(t, "7", event.Subject())
		})
	}
}

func TestGitRefInfoFromRecord(t *testing.T) {
	const sha = "0123456789abcdef0123456789abcdef01234567"

	tests := []struct {
		name   string
		gitRef string
		hash   string
		want   gitRefInfo
	}{
		{name: "branch", gitRef: "branch/master", hash: sha, want: gitRefInfo{Ref: "refs/heads/master", SHA: sha}},
		{name: "tag", gitRef: "tag/v9.0.0", hash: sha, want: gitRefInfo{Ref: "refs/tags/v9.0.0", SHA: sha}},
		{name: "commit", gitRef: "commit/" + sha, hash: sha, want: gitRefInfo{Ref: sha, SHA: sha}},
		{name: "raw sha", gitRef: sha, hash: sha, want: gitRefInfo{Ref: sha, SHA: sha}},
		{name: "pull keeps no base ref", gitRef: "pull/42", hash: sha, want: gitRefInfo{SHA: sha}},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			got := gitRefInfoFromRecord(&ent.DevBuild{GitRef: tt.gitRef, GitHash: tt.hash})
			require.Equal(t, tt.want, got)
		})
	}
}

func TestTriggerTknBuild_CloudEventFailure(t *testing.T) {
	// A closed listener forces a transport error, which the client reports as a
	// non-ACK result.
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {}))
	target := server.URL
	server.Close()

	client, err := cloudevents.NewClientHTTP(cloudevents.WithTarget(target))
	require.NoError(t, err)

	logger := zerolog.New(io.Discard)
	s := &devbuildsrvc{logger: &logger, tektonCloudEventClient: client}
	record := &ent.DevBuild{
		ID:         9,
		GithubRepo: "pingcap/pd",
		GitRef:     "branch/master",
		Platform:   LinuxAmd64,
	}

	_, err = s.triggerTknBuild(context.Background(), record, gitRefInfo{Ref: "refs/heads/master", SHA: "sha"})
	require.Error(t, err)
}

func TestBuildReportBinaryTags(t *testing.T) {
	const version = "v8.5.6-20250101-123abcd-2-gabcdef0123_linux_amd64"
	const exact = "pull-1-abcdef0_linux_amd64"
	const ref = "pull-1_linux_amd64"
	pr := tknv1.PipelineRun{}
	pr.Spec.Params = tknv1.Params{
		{Name: "os", Value: *tknv1.NewStructuredValues("linux")},
		{Name: "arch", Value: *tknv1.NewStructuredValues("amd64")},
	}
	result := fmt.Sprintf(`oci:
  repo: registry:5000/tidb/package
  tag: %[1]s
  tags: [%[1]s, %[2]s, %[3]s, ""]
files: [tidb.tar.gz, tidb.tar.gz.sha256]
`, exact, ref, version)
	pr.Status.Results = []tknv1.PipelineRunResult{{Name: "pushed-binaries", Value: *tknv1.NewStructuredValues(result)}}
	artifacts, _ := extractArtifactsFromResults(pr.Status.Results, pr.Spec.Params)
	require.Len(t, artifacts, 3)
	require.Equal(t, exact, artifacts[0].Tag)

	report := buildBuildReport([]tknv1.PipelineRun{pr})
	require.Len(t, report.Binaries, 3)
	info := buildNotificationInfo(&ent.DevBuild{Status: "SUCCESS", BuildReport: *report})
	require.Len(t, info.Binaries, 1)
	require.Equal(t, "registry:5000/tidb/package:"+version+"/tidb.tar.gz", info.Binaries[0].OciReference)
	api := transformBuildReport(report)
	require.Len(t, api.Binaries, 3)
	for i, tag := range []string{version, exact, ref} {
		require.Equal(t, tag, report.Binaries[i].Tag)
		bin := api.Binaries[i]
		require.Equal(t, LinuxAmd64, *bin.Platform)
		require.Equal(t, tag, bin.OciFile.Tag)
		require.Equal(t, tag, bin.Sha256OCIFile.Tag)
		require.Equal(t, "tidb.tar.gz.sha256", bin.Sha256OCIFile.File)
	}
}

func TestTransformBuildReportPriorities(t *testing.T) {
	// Old rows can contain artifacts in PipelineRun completion order.
	type entry struct{ platform, tag, repo string }
	want := []entry{
		{MultiArch, "v8.5.6-20250101-123abcd-2-gabcdef0123", "tidb"},
		{MultiArch, "v8.5.6-2-gabcdef0123", "br"},
		{MultiArch, "v8.5.6-2-gabcdef0123", "tidb"},
		{MultiArch, "v8.5.6-20250101-123abcd", "tidb"},
		{MultiArch, "v8.5.6", "tidb"},
		{MultiArch, "v8.5", "tidb"},
		{MultiArch, "pull-1-abcdef0", "br"},
		{MultiArch, "pull-1", "br"},
		{MultiArch, "latest", "br"},
		{LinuxAmd64, "v8.5.6_linux_amd64", "tidb"},
		{LinuxAmd64, "release-8.5-abcdef0_linux_amd64", "tidb"},
		{LinuxAmd64, "release-8.5_linux_amd64", "br"},
		{LinuxArm64, "v8.5.6_linux_arm64", "br"},
	}
	record := &ent.DevBuild{}
	for i := len(want) - 1; i >= 0; i-- {
		e := want[i]
		repo := "registry:5000/" + e.repo
		record.BuildReport.Binaries = append(record.BuildReport.Binaries, schema.OciArtifact{
			Platform: e.platform, Repo: repo, Tag: e.tag, Files: []string{"bin.tar.gz"},
		})
		record.BuildReport.Images = append(record.BuildReport.Images, schema.ImageArtifact{
			Platform: e.platform, URL: repo + ":" + e.tag,
		})
	}
	record.TektonStatus.Pipelines = []schema.TektonPipelineRun{{URL: "https://example.org/a"}, {}, {URL: "https://example.org/b"}}
	status := transformDevBuild(record).Status
	require.Equal(t, []string{"https://example.org/a", "https://example.org/b"}, status.PipelineViewURLs)
	require.Len(t, status.BuildReport.Images, len(want))
	require.Len(t, status.BuildReport.Binaries, len(want))
	for i, e := range want {
		bin, img := status.BuildReport.Binaries[i], status.BuildReport.Images[i]
		require.Equal(t, e.platform, *bin.Platform)
		require.Equal(t, e.platform, img.Platform)
		require.Equal(t, "registry:5000/"+e.repo+":"+e.tag, img.URL)
		require.Equal(t, img.URL, bin.OciFile.Repo+":"+bin.OciFile.Tag)
	}
	require.Equal(t, LinuxArm64, record.BuildReport.Images[0].Platform)
	require.Equal(t, LinuxArm64, record.BuildReport.Binaries[0].Platform)
}

func TestExtractBinaryTagCompatibility(t *testing.T) {
	for _, tc := range []struct {
		oci  string
		want []string
	}{
		{"tag: master", []string{"master"}},
		{"tag: master, tags: [v8.5.6, v8.5.6]", []string{"master", "v8.5.6"}},
		{"tags: [v8.5.6]", []string{"v8.5.6"}},
		{"tags: []", nil},
	} {
		t.Run(tc.oci, func(t *testing.T) {
			result := "oci: {repo: registry/pkg, " + tc.oci + "}\nfiles: [bin.tar.gz]"
			binaries, _ := extractArtifactsFromResults([]tknv1.PipelineRunResult{
				{Name: "pushed-binaries", Value: *tknv1.NewStructuredValues(result)},
			}, nil)
			var tags []string
			for _, binary := range binaries {
				tags = append(tags, binary.Tag)
			}
			require.Equal(t, tc.want, tags)
		})
	}
}
