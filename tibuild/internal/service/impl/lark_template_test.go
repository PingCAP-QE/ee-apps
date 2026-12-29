package impl

import (
	"encoding/json"
	"strings"
	"testing"
)

func TestNewLarkCardJSON(t *testing.T) {
	tests := []struct {
		name    string
		info    *NotificationInfo
		wantErr bool
	}{
		{
			name: "success status",
			info: &NotificationInfo{
				BuildID:  1001,
				Product:  "tidb",
				Version:  "v8.5.0",
				Status:   "SUCCESS",
				Platform: "linux/amd64",
				GitRef:   "abc123",
			},
		},
		{
			name: "failure status",
			info: &NotificationInfo{
				BuildID:  1002,
				Product:  "tidb",
				Version:  "v8.5.0",
				Status:   "FAILURE",
				Platform: "linux/amd64",
				GitRef:   "abc123",
			},
		},
		{
			name: "error status",
			info: &NotificationInfo{
				BuildID:  1003,
				Product:  "tidb",
				Version:  "v8.5.0",
				Status:   "ERROR",
				Platform: "linux/amd64",
				GitRef:   "abc123",
			},
		},
		{
			name: "aborted status",
			info: &NotificationInfo{
				BuildID:  1004,
				Product:  "tidb",
				Version:  "v8.5.0",
				Status:   "ABORTED",
				Platform: "linux/amd64",
				GitRef:   "abc123",
			},
		},
		{
			name: "processing status",
			info: &NotificationInfo{
				BuildID:  1005,
				Product:  "tidb",
				Version:  "v8.5.0",
				Status:   "PROCESSING",
				Platform: "linux/amd64",
				GitRef:   "abc123",
			},
		},
		{
			name: "with pipeline runs",
			info: &NotificationInfo{
				BuildID:  1006,
				Product:  "tidb",
				Version:  "v8.5.0",
				Status:   "SUCCESS",
				Platform: "linux/amd64",
				GitRef:   "abc123",
				PipelineRuns: []PipelineRunInfo{
					{Name: "build-pipeline", Status: "Succeeded", URL: "https://tekton.example.com/run/1"},
					{Name: "test-pipeline", Status: "Failed", URL: "https://tekton.example.com/run/2"},
				},
			},
		},
		{
			name: "with error message",
			info: &NotificationInfo{
				BuildID:  1007,
				Product:  "tidb",
				Version:  "v8.5.0",
				Status:   "ERROR",
				Platform: "linux/amd64",
				GitRef:   "abc123",
				ErrMsg:   "compilation failed: missing dependency",
			},
		},
		{
			name: "with github repo",
			info: &NotificationInfo{
				BuildID:    1008,
				Product:    "tidb",
				Version:    "v8.5.0",
				Status:     "success",
				Platform:   "linux/amd64",
				GitRef:     "abc123",
				GithubRepo: "pingcap/tidb",
			},
		},
		{
			name: "full info",
			info: &NotificationInfo{
				BuildID:    1009,
				Product:    "tidb",
				Version:    "v8.5.0",
				Status:     "success",
				CreatedBy:  "testuser",
				GitRef:     "abc123",
				GithubRepo: "pingcap/tidb",
				Platform:   "linux/amd64",
				ErrMsg:     "",
				PipelineRuns: []PipelineRunInfo{
					{Name: "build", Status: "Succeeded", URL: "https://tekton.example.com/run/1"},
				},
			},
		},
		{
			name: "success with build report",
			info: &NotificationInfo{
				BuildID:    1010,
				Product:    "tidb",
				Version:    "v8.5.0",
				Status:     "success",
				Platform:   "linux/amd64",
				GitRef:     "abc123",
				CreatedBy:  "ci-bot",
				GithubRepo: "pingcap/tidb",
				GitSha:     "a1b2c3d4e5f6g7h8i9j0",
				Images: []ImageInfo{
					{Platform: "linux/amd64", URL: "registry.example.com/tidb/v8.5.0:amd64"},
					{Platform: "linux/arm64", URL: "registry.example.com/tidb/v8.5.0:arm64"},
				},
				Binaries: []BinaryInfo{
					{OciReference: "registry.example.com/devbuild/tidb:v8.5.0-a1b2c3d4/tidb-server-linux-amd64.tar.gz"},
					{OciReference: "registry.example.com/devbuild/tidb:v8.5.0-a1b2c3d4/tidb-server-linux-arm64.tar.gz"},
				},
			},
		},
		{
			name: "hotfix status",
			info: &NotificationInfo{
				BuildID:  1011,
				Product:  "tidb",
				Edition:  "enterprise",
				Version:  "v8.5.0",
				IsHotfix: true,
				Status:   "SUCCESS",
				Platform: "linux/amd64",
				GitRef:   "abc123",
			},
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			jsonStr, err := NewLarkCardJSON(tt.info)
			if (err != nil) != tt.wantErr {
				t.Fatalf("NewLarkCardJSON() error = %v, wantErr %v", err, tt.wantErr)
			}
			if tt.wantErr {
				return
			}

			var result map[string]any
			if err := json.Unmarshal([]byte(jsonStr), &result); err != nil {
				t.Fatalf("NewLarkCardJSON() returned invalid JSON: %v", err)
			}

			card := result

			header, ok := card["header"].(map[string]any)
			if !ok {
				t.Fatal("missing 'header' key in card")
			}

			wantColor := StatusColor(tt.info.Status)
			if got := header["template"]; got != wantColor {
				t.Errorf("header.template = %v, want %v", got, wantColor)
			}

			title, ok := header["title"].(map[string]any)
			if !ok {
				t.Fatal("missing 'title' key in header")
			}
			titleContent, _ := title["content"].(string)
			if tt.info.Edition != "" && !strings.Contains(titleContent, tt.info.Edition) {
				t.Errorf("title.content %q missing edition %q", titleContent, tt.info.Edition)
			}
			if strings.Contains(titleContent, tt.info.Version) {
				t.Errorf("title.content %q should not contain version %q", titleContent, tt.info.Version)
			}
			if tt.info.IsHotfix && !strings.Contains(titleContent, "[hotfix]") {
				t.Errorf("title.content %q missing hotfix scenario", titleContent)
			}

			// Verify elements exist
			elements, ok := card["body"].(map[string]any)["elements"].([]any)
			if !ok {
				t.Fatal("missing 'elements' key in card")
			}

			// For success with build report, verify build report content appears
			if tt.info.GitSha != "" {
				foundGitSha := false
				for _, el := range elements {
					if elMap, ok := el.(map[string]any); ok {
						if content, ok := elMap["content"].(string); ok {
							if strings.Contains(content, tt.info.GitSha) {
								foundGitSha = true
								break
							}
						}
					}
				}
				if !foundGitSha {
					t.Errorf("build report content with GitSha %q not found in elements", tt.info.GitSha)
				}
			}
		})
	}
}

func TestNewLarkCardWithGoTemplate(t *testing.T) {
	info := &NotificationInfo{
		BuildID:  2001,
		Product:  "tidb",
		Edition:  "community",
		Version:  "v8.5.0",
		Status:   "SUCCESS",
		Platform: "linux/amd64",
		GitRef:   "abc123",
	}

	card, err := NewLarkCardWithGoTemplate(info)
	if err != nil {
		t.Fatalf("NewLarkCardWithGoTemplate() unexpected error: %v", err)
	}

	header, ok := card["header"].(map[string]any)
	if !ok {
		t.Fatal("missing 'header' key in card")
	}

	if got := header["template"]; got != "green" {
		t.Errorf("header.template = %v, want green", got)
	}

	title, ok := header["title"].(map[string]any)
	if !ok {
		t.Fatal("missing 'title' key in header")
	}

	wantTitle := "✅ [dev] DevBuild #2001 - tidb community"
	if got := title["content"]; got != wantTitle {
		t.Errorf("title.content = %v, want %v", got, wantTitle)
	}
}

func TestStatusColor(t *testing.T) {
	tests := []struct {
		status string
		want   string
	}{
		{"SUCCESS", "green"},
		{"FAILURE", "red"},
		{"ERROR", "red"},
		{"ABORTED", "orange"},
		{"PROCESSING", "blue"},
		{"RUNNING", "blue"},
		{"unknown", "grey"},
		{"", "grey"},
	}

	for _, tt := range tests {
		if got := StatusColor(tt.status); got != tt.want {
			t.Errorf("StatusColor(%q) = %q, want %q", tt.status, got, tt.want)
		}
	}
}

func TestStatusEmoji(t *testing.T) {
	tests := []struct {
		status string
		want   string
	}{
		{"SUCCESS", "✅"},
		{"FAILURE", "❌"},
		{"ERROR", "❌"},
		{"ABORTED", "🚫"},
		{"PROCESSING", "🔄"},
		{"RUNNING", "🔄"},
		{"unknown", "⏳"},
		{"", "⏳"},
	}

	for _, tt := range tests {
		if got := StatusEmoji(tt.status); got != tt.want {
			t.Errorf("StatusEmoji(%q) = %q, want %q", tt.status, got, tt.want)
		}
	}
}
