package buildplan

import (
	"encoding/json"
	"strconv"
)

// GCPPipelineRun uses the existing GCP ee-cd runtime and configured GSA registry. The
// operator must establish authenticated task/log/artifact reads before creating
// this resource with their existing Kubernetes write identity.
func (p Plan) GCPPipelineRun() map[string]any {
	params := []map[string]string{}
	for _, pair := range [][2]string{
		{"scenario", p.Scenario}, {"gsa-request-id", p.ID},
		{"git-url", "https://github.com/" + p.Registration.Fork + ".git"},
		{"expected-tree", p.Tree}, {"build-request-expires", strconv.FormatInt(p.ExpiresAt.Unix(), 10)}, {"git-revision", p.HeadSHA}, {"git-ref", p.HeadSHA}, {"git-refspec", ""},
		{"component", "tidb"}, {"os", "linux"}, {"arch", "amd64"}, {"profile", "release"},
		{"registry", p.Registry},
		{"publisher-url", ""}, {"image-publisher-url", ""}, {"fetch-external", "false"},
		{"git-auth-app", "false"}, {"git-auth-broker-url", "https://github-token-broker-gcp.pingcap.net"},
	} {
		params = append(params, map[string]string{"name": pair[0], "value": pair[1]})
	}
	return map[string]any{
		"apiVersion": "tekton.dev/v1", "kind": "PipelineRun",
		"metadata": map[string]any{
			"name": "gsa-" + p.ID, "namespace": "ee-cd",
			"labels":      map[string]string{"tibuild.pingcap.net/scenario": "gsa", "tibuild.pingcap.net/access": "authenticated"},
			"annotations": map[string]string{"tibuild.pingcap.net/tests": "not_run", "tibuild.pingcap.net/expected-tree": p.Tree, "tibuild.pingcap.net/requested-by": p.RequestedBy},
		},
		"spec": map[string]any{
			"pipelineRef":     map[string]string{"name": "pingcap-build-package-linux"},
			"params":          params,
			"timeouts":        map[string]string{"pipeline": "2h"},
			"taskRunTemplate": map[string]any{"podTemplate": map[string]any{"nodeSelector": map[string]string{"kubernetes.io/arch": "amd64"}}},
			"taskRunSpecs": []map[string]any{
				{"pipelineTaskName": "checkout", "serviceAccountName": "gsa-checkout"},
				{"pipelineTaskName": "build-binaries", "serviceAccountName": "image-releaser", "stepSpecs": []map[string]any{{"name": "build", "computeResources": map[string]any{"requests": map[string]string{"memory": "16Gi", "cpu": "4"}, "limits": map[string]string{"memory": "16Gi", "cpu": "4"}}}}},
				{"pipelineTaskName": "build-images", "serviceAccountName": "image-releaser"},
			},
			"workspaces": []map[string]any{
				{"name": "gsa-source-token", "secret": map[string]string{"secretName": "gsa-source-token"}},
				{"name": "source", "volumeClaimTemplate": map[string]any{"spec": map[string]any{"storageClassName": "hyperdisk-rwo", "accessModes": []string{"ReadWriteOnce"}, "resources": map[string]any{"requests": map[string]string{"storage": "20Gi"}}}}},
			},
		},
	}
}

func (p Plan) MarshalDocument() ([]byte, error) {
	return json.MarshalIndent(struct {
		Plan        Plan           `json:"plan"`
		PipelineRun map[string]any `json:"pipeline_run"`
	}{p, p.GCPPipelineRun()}, "", "  ")
}
