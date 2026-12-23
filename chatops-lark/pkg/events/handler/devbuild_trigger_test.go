package handler

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	tokenpkg "github.com/PingCAP-QE/ee-apps/chatops-lark/pkg/token"
)

func TestDevbuildHelpOmitsRemovedOptions(t *testing.T) {
	if strings.Contains(devBuildHelpText, "poll") {
		t.Error("devbuild help should not mention poll")
	}
	if strings.Contains(devBuildHelpText, "pushGCR") {
		t.Error("devbuild help should not mention pushGCR")
	}
	if strings.Contains(strings.ToLower(devBuildHelpText), "jenkins") {
		t.Error("devbuild help should not offer the retired Jenkins engine")
	}
}

func TestRunCommandDevbuildTriggerRejectsUnsupportedEngineBeforeRequest(t *testing.T) {
	for _, product := range []string{"tidb", "tikv", "pd", "tiflash", "tidb-cse", "pd-cse", "tidb-operator-cse", "cassandra-on-mysql", "qdrant-on-tidb"} {
		t.Run(product, func(t *testing.T) {
			calls := 0
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				calls++
				w.Header().Set("Content-Type", "application/json")
				_, _ = w.Write([]byte(`{"id":123}`))
			}))
			defer server.Close()
			ctx := context.WithValue(context.Background(), cfgKeyDevBuildURL, server.URL+"/api/v2/devbuilds")
			ctx = context.WithValue(ctx, ctxKeyLarkSenderEmail, "user@example.com")
			for _, engine := range []string{"jenkins", "JENKINS", "jenkin", "unknown", "TEKTON"} {
				for _, engineArgs := range [][]string{{"--engine", engine}, {"--engine=" + engine, "--dryrun"}} {
					args := append([]string{"--product", product, "--version", "v8.5.0", "--gitRef", "branch/master"}, engineArgs...)
					message, err := runCommandDevbuildTrigger(ctx, args)
					if err == nil || !strings.Contains(err.Error(), "use --engine tekton or omit --engine") {
						t.Errorf("expected a local engine error for %v, got message=%q err=%v", engineArgs, message, err)
					}
					if strings.EqualFold(engine, "jenkins") && (err == nil || !strings.Contains(err.Error(), "Jenkins engine has been retired")) {
						t.Errorf("expected a retirement message for %v, got %v", engineArgs, err)
					}
				}
			}
			if calls != 0 {
				t.Errorf("unsupported engine reached the API: %d requests", calls)
			}
		})
	}
}

func TestRunCommandDevbuildTriggerUsesV2RequestAndIgnoresPushGCR(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			t.Errorf("expected POST request, got %s", r.Method)
		}
		if r.URL.Path != "/api/v2/builds/dev" {
			t.Errorf("expected v2 devbuild path, got %s", r.URL.Path)
		}
		if r.URL.Query().Get("dryrun") != "false" {
			t.Errorf("expected dryrun=false, got %s", r.URL.RawQuery)
		}

		var body map[string]any
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Fatalf("decode request body: %v", err)
		}
		if body["createdBy"] != "user@example.com" {
			t.Errorf("unexpected createdBy: %#v", body["createdBy"])
		}
		if _, ok := body["meta"]; ok {
			t.Error("v2 request should not contain meta")
		}
		if _, ok := body["spec"]; ok {
			t.Error("v2 request should not contain spec")
		}

		request, ok := body["request"].(map[string]any)
		if !ok {
			t.Fatalf("expected request object, got %#v", body["request"])
		}
		if request["product"] != "tidb" || request["version"] != "v8.5.0" || request["gitRef"] != "branch/master" {
			t.Errorf("unexpected required request fields: %#v", request)
		}
		if _, ok := request["isPushGCR"]; ok {
			t.Error("pushGCR should not be forwarded to the v2 API")
		}

		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]int{"id": 123})
	}))
	defer server.Close()

	ctx := context.WithValue(context.Background(), cfgKeyDevBuildURL, server.URL+"/api/v2/devbuilds")
	ctx = context.WithValue(ctx, ctxKeyLarkSenderEmail, "user@example.com")
	message, err := runCommandDevbuildTrigger(ctx, []string{
		"--product", "tidb",
		"--version", "v8.5.0",
		"--gitRef", "branch/master",
		"--pushGCR",
	})
	if err != nil {
		t.Fatalf("runCommandDevbuildTrigger() error = %v", err)
	}
	if message != "build id is 123" {
		t.Errorf("runCommandDevbuildTrigger() = %q, want %q", message, "build id is 123")
	}
}

func TestRunCommandDevbuildTriggerRoutesHotfix(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/tibuild/api/v2/builds/hotfix" || r.URL.Query().Get("dryrun") != "true" {
			t.Errorf("unexpected TiBuild URL %s", r.URL)
		}
		var body devbuildCreateRequest
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil || !body.Request.IsHotfix {
			t.Errorf("missing hotfix request semantics: %v", err)
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"id":123}`))
	}))
	defer server.Close()
	ctx := context.WithValue(context.Background(), cfgKeyDevBuildURL, server.URL+"/tibuild/api/v2/builds/")
	ctx = context.WithValue(ctx, ctxKeyLarkSenderEmail, "user@example.com")
	if _, err := runCommandDevbuildTrigger(ctx, []string{"--product", "tidb", "--gitRef", "branch/master", "--hotfix", "--dryrun"}); err != nil {
		t.Fatal(err)
	}
}

func TestRunCommandDevbuildTriggerOmitsVersionWithoutFlag(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			Request map[string]json.RawMessage `json:"request"`
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Errorf("decode request body: %v", err)
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		if body.Request == nil {
			t.Error("request body should contain a request object")
		}
		if _, ok := body.Request["version"]; ok {
			t.Errorf("request without the version flag sent a version: %s", body.Request["version"])
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"id":123}`))
	}))
	defer server.Close()

	ctx := context.WithValue(context.Background(), cfgKeyDevBuildURL, server.URL+"/api/v2/devbuilds")
	ctx = context.WithValue(ctx, ctxKeyLarkSenderEmail, "user@example.com")
	message, err := runCommandDevbuildTrigger(ctx, []string{"--product", "tidb", "--gitRef", "branch/master"})
	if err != nil {
		t.Fatalf("runCommandDevbuildTrigger() error = %v", err)
	}
	if message != "build id is 123" {
		t.Errorf("runCommandDevbuildTrigger() = %q, want %q", message, "build id is 123")
	}
}

func TestParseCommandDevbuildTrigger(t *testing.T) {
	tests := []struct {
		name     string
		args     []string
		expected *triggerParams
		wantErr  bool
	}{
		{
			name: "legacy usage with version",
			args: []string{"-product", "tidb", "-version", "v6.1.0", "-gitRef", "master"},
			expected: &triggerParams{
				product:    "tidb",
				version:    "v6.1.0",
				gitRef:     "master",
				edition:    "community", // default
				platform:   "",
				buildEnvs:  []string{},
				pushGCR:    false,
				hotfix:     false,
				dryRun:     false,
				githubRepo: "",
				features:   "",
				engine:     "tekton",
			},
			wantErr: false,
		},
		{
			name:     "missing product flag",
			args:     []string{"-version", "v6.1.0", "-gitRef", "master"}, // missing product
			expected: nil,
			wantErr:  true,
		},
		{
			name: "required flags without version",
			args: []string{"--product", "tidb", "--gitRef", "master"},
			expected: &triggerParams{
				product: "tidb",
				gitRef:  "master",
				edition: "community",
				engine:  "tekton",
			},
		},
		{
			name:     "missing gitRef flag",
			args:     []string{"-product", "tidb", "-version", "v6.1.0"}, // missing gitRef
			expected: nil,
			wantErr:  true,
		},
		{
			name:     "invalid flag",
			args:     []string{"-invalidFlag", "value", "-product", "tidb", "-version", "v6.1.0", "-gitRef", "master"},
			expected: nil,
			wantErr:  true,
		},
		{
			name: "with optional flags",
			args: []string{
				"-product", "tidb",
				"-version", "v6.1.0",
				"-gitRef", "master",
				"-edition", "enterprise",
				"-platform", "linux/amd64",
				"-pushGCR",
				"-hotfix",
				"-dryrun",
				"-githubRepo", "pingcap/tidb",
				"-features", "failpoint",
				"-buildEnv", "GO_VERSION=1.17",
				"-buildEnv", "GOPROXY=https://goproxy.io",
			},
			expected: &triggerParams{
				product:    "tidb",
				version:    "v6.1.0",
				gitRef:     "master",
				edition:    "enterprise",
				platform:   "linux/amd64",
				buildEnvs:  []string{"GO_VERSION=1.17", "GOPROXY=https://goproxy.io"},
				pushGCR:    true,
				hotfix:     true,
				dryRun:     true,
				githubRepo: "pingcap/tidb",
				features:   "failpoint",
				engine:     "tekton",
			},
			wantErr: false,
		},
		{
			name: "with long form flags",
			args: []string{
				"--product", "tidb",
				"--version", "v6.1.0",
				"--gitRef", "master",
				"--edition", "enterprise",
				"--platform", "linux/amd64",
			},
			expected: &triggerParams{
				product:    "tidb",
				version:    "v6.1.0",
				gitRef:     "master",
				edition:    "enterprise",
				platform:   "linux/amd64",
				buildEnvs:  []string{},
				pushGCR:    false,
				hotfix:     false,
				dryRun:     false,
				githubRepo: "",
				features:   "",
				engine:     "tekton",
			},
			wantErr: false,
		},
		{
			name: "with plugin reference",
			args: []string{
				"--product", "tidb",
				"--version", "v6.1.0",
				"--gitRef", "master",
				"--pluginGitRef", "main",
			},
			expected: &triggerParams{
				product:      "tidb",
				version:      "v6.1.0",
				gitRef:       "master",
				edition:      "community",
				platform:     "",
				pluginGitRef: "main",
				buildEnvs:    []string{},
				pushGCR:      false,
				hotfix:       false,
				dryRun:       false,
				githubRepo:   "",
				features:     "",
				engine:       "tekton",
			},
			wantErr: false,
		},
		{
			name: "with docker build parameters",
			args: []string{
				"--product", "tidb",
				"--version", "v6.1.0",
				"--gitRef", "master",
				"--productDockerfile", "dockerfile/tidb.Dockerfile",
				"--productBaseImg", "alpine:3.15",
				"--builderImg", "golang:1.17-alpine",
				"--targetImg", "pingcap/tidb:latest",
				"--engine", "tekton",
			},
			expected: &triggerParams{
				product:           "tidb",
				version:           "v6.1.0",
				gitRef:            "master",
				edition:           "community",
				platform:          "",
				productDockerfile: "dockerfile/tidb.Dockerfile",
				productBaseImg:    "alpine:3.15",
				builderImg:        "golang:1.17-alpine",
				targetImg:         "pingcap/tidb:latest",
				engine:            "tekton",
				buildEnvs:         []string{},
				pushGCR:           false,
				hotfix:            false,
				dryRun:            false,
				githubRepo:        "",
				features:          "",
			},
			wantErr: false,
		},
		{
			name: "short form flags for edition and platform",
			args: []string{
				"--product", "tidb",
				"--version", "v6.1.0",
				"--gitRef", "master",
				"-e", "enterprise",
				"-p", "linux/amd64",
			},
			expected: &triggerParams{
				product:    "tidb",
				version:    "v6.1.0",
				gitRef:     "master",
				edition:    "enterprise",
				platform:   "linux/amd64",
				buildEnvs:  []string{},
				pushGCR:    false,
				hotfix:     false,
				dryRun:     false,
				githubRepo: "",
				features:   "",
				engine:     "tekton",
			},
			wantErr: false,
		},
		{
			name: "mixed option order",
			args: []string{
				"-gitRef", "master",
				"-product", "tidb",
				"-version", "v6.1.0",
			},
			expected: &triggerParams{
				product:    "tidb",
				version:    "v6.1.0",
				gitRef:     "master",
				edition:    "community",
				platform:   "",
				buildEnvs:  []string{},
				pushGCR:    false,
				hotfix:     false,
				dryRun:     false,
				githubRepo: "",
				features:   "",
				engine:     "tekton",
			},
			wantErr: false,
		},
		{
			name: "tekton experiment profile",
			args: []string{
				"-product", "tidb",
				"-version", "v6.1.0",
				"-gitRef", "master",
				"-e", "experiment",
				"-p", "linux/amd64",
				"--engine", "tekton",
			},
			expected: &triggerParams{
				product:    "tidb",
				version:    "v6.1.0",
				gitRef:     "master",
				edition:    "experiment",
				platform:   "linux/amd64",
				buildEnvs:  []string{},
				pushGCR:    false,
				hotfix:     false,
				dryRun:     false,
				githubRepo: "",
				features:   "",
				engine:     "tekton",
			},
			wantErr: false,
		},
		{
			name: "tikv default use tekton engine when not hotfix",
			args: []string{
				"-product", "tikv",
				"-version", "v8.5.4",
				"-gitRef", "master",
				"-e", "community",
				"-p", "linux/amd64",
			},
			expected: &triggerParams{
				product:    "tikv",
				version:    "v8.5.4",
				gitRef:     "master",
				edition:    "community",
				platform:   "linux/amd64",
				buildEnvs:  []string{},
				pushGCR:    false,
				hotfix:     false,
				dryRun:     false,
				githubRepo: "",
				features:   "",
				engine:     "tekton",
			},
			wantErr: false,
		},
		{
			name: "tiflash default use tekton engine",
			args: []string{
				"-product", "tiflash",
				"-version", "v8.5.4",
				"-gitRef", "master",
				"-e", "community",
				"-p", "linux/amd64",
			},
			expected: &triggerParams{
				product:    "tiflash",
				version:    "v8.5.4",
				gitRef:     "master",
				edition:    "community",
				platform:   "linux/amd64",
				buildEnvs:  []string{},
				pushGCR:    false,
				hotfix:     false,
				dryRun:     false,
				githubRepo: "",
				features:   "",
				engine:     "tekton",
			},
			wantErr: false,
		},
		{
			name:     "no arguments",
			args:     []string{},
			expected: nil,
			wantErr:  true,
		},
	}

	compareTriggerParams := func(got, expected *triggerParams) bool {
		// t.Helper()
		if got == nil && expected == nil {
			return true
		}
		if got == nil || expected == nil {
			return false
		}

		if got.product != expected.product {
			t.Logf("product mismatch: got %s, want %s", got.product, expected.product)
			return false
		}
		if got.edition != expected.edition {
			t.Logf("edition mismatch: got %s, want %s", got.edition, expected.edition)
			return false
		}
		if got.version != expected.version {
			t.Logf("version mismatch: got %s, want %s", got.version, expected.version)
			return false
		}
		if got.platform != expected.platform {
			t.Logf("platform mismatch: got %s, want %s", got.platform, expected.platform)
			return false
		}
		if got.gitRef != expected.gitRef {
			t.Logf("gitRef mismatch: got %s, want %s", got.gitRef, expected.gitRef)
			return false
		}
		if got.pluginGitRef != expected.pluginGitRef {
			t.Logf("pluginGitRef mismatch: got %s, want %s", got.pluginGitRef, expected.pluginGitRef)
			return false
		}
		if got.githubRepo != expected.githubRepo {
			t.Logf("githubRepo mismatch: got %s, want %s", got.githubRepo, expected.githubRepo)
			return false
		}
		if got.features != expected.features {
			t.Logf("features mismatch: got %s, want %s", got.features, expected.features)
			return false
		}
		if got.productDockerfile != expected.productDockerfile {
			t.Logf("productDockerfile mismatch: got %s, want %s", got.productDockerfile, expected.productDockerfile)
			return false
		}
		if got.productBaseImg != expected.productBaseImg {
			t.Logf("productBaseImg mismatch: got %s, want %s", got.productBaseImg, expected.productBaseImg)
			return false
		}
		if got.builderImg != expected.builderImg {
			t.Logf("builderImg mismatch: got %s, want %s", got.builderImg, expected.builderImg)
			return false
		}
		if got.targetImg != expected.targetImg {
			t.Logf("targetImg mismatch: got %s, want %s", got.targetImg, expected.targetImg)
			return false
		}
		if got.engine != expected.engine {
			t.Logf("engine mismatch: got %s, want %s", got.engine, expected.engine)
			return false
		}
		if !slices.Equal(got.buildEnvs, expected.buildEnvs) {
			t.Logf("buildEnvs mismatch: got %v, want %v", got.buildEnvs, expected.buildEnvs)
			return false
		}
		if got.hotfix != expected.hotfix {
			t.Logf("hotfix mismatch: got %v, want %v", got.hotfix, expected.hotfix)
			return false
		}
		if got.pushGCR != expected.pushGCR {
			t.Logf("pushGCR mismatch: got %v, want %v", got.pushGCR, expected.pushGCR)
			return false
		}
		if got.dryRun != expected.dryRun {
			t.Logf("dryRun mismatch: got %v, want %v", got.dryRun, expected.dryRun)
			return false
		}

		return true
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			got, err := parseCommandDevbuildTrigger(tt.args)
			if (err != nil) != tt.wantErr {
				t.Errorf("parseCommandDevbuildTrigger() error = %v, wantErr %v", err, tt.wantErr)
				return
			}
			if !compareTriggerParams(got, tt.expected) {
				t.Errorf("parseCommandDevbuildTrigger() = %v, want %v", got, tt.expected)
			}
		})
	}
}

// TestArrayFlags tests the custom flag implementation for array flags
func TestArrayFlags(t *testing.T) {
	var flags arrayFlags

	// Test initial state
	if flags.String() != "" {
		t.Errorf("Expected empty string for initial arrayFlags.String(), got %q", flags.String())
	}

	// Test adding values
	flags.Set("value1")
	if flags.String() != "value1" {
		t.Errorf("Expected 'value1' after first Set(), got %q", flags.String())
	}

	flags.Set("value2")
	if flags.String() != "value1,value2" {
		t.Errorf("Expected 'value1,value2' after second Set(), got %q", flags.String())
	}

	// Test that the underlying slice has the expected values
	expected := arrayFlags{"value1", "value2"}
	if !slices.Equal(flags, expected) {
		t.Errorf("Expected %v, got %v", expected, flags)
	}
}

// TestRunCommandDevbuildTriggerPresentsItsServiceAccountToken pins that an
// in-cluster caller proves who it is. TiBuild verifies the token with a
// TokenReview; without it, the request reaches TiBuild with no principal.
func TestRunCommandDevbuildTriggerPresentsItsServiceAccountToken(t *testing.T) {
	const token = "eyJhbGciOiJSUzI1NiJ9.payload.signature"
	var gotAuth string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotAuth = r.Header.Get("Authorization")
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]int{"id": 7})
	}))
	defer server.Close()

	path := filepath.Join(t.TempDir(), "token")
	if err := os.WriteFile(path, []byte(token+"\n"), 0o600); err != nil {
		t.Fatalf("write token: %v", err)
	}

	ctx := context.WithValue(context.Background(), cfgKeyDevBuildURL, server.URL+"/api/v2/devbuilds")
	ctx = context.WithValue(ctx, ctxKeyLarkSenderEmail, "user@example.com")
	ctx = context.WithValue(ctx, ctxKeyServiceAccountToken, tokenpkg.NewSource(path))

	if _, err := runCommandDevbuildTrigger(ctx, []string{
		"--product", "tidb", "--version", "v8.5.0", "--gitRef", "branch/master",
	}); err != nil {
		t.Fatalf("runCommandDevbuildTrigger() error = %v", err)
	}
	if want := "Bearer " + token; gotAuth != want {
		t.Fatalf("Authorization = %q, want %q", gotAuth, want)
	}
}

// TestRunCommandDevbuildTriggerStillWorksWithoutAToken keeps local runs and
// older deployments working: no token means no header, not a failed request.
func TestRunCommandDevbuildTriggerStillWorksWithoutAToken(t *testing.T) {
	var gotAuth string
	var present bool
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotAuth = r.Header.Get("Authorization")
		_, present = r.Header["Authorization"]
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]int{"id": 8})
	}))
	defer server.Close()

	ctx := context.WithValue(context.Background(), cfgKeyDevBuildURL, server.URL+"/api/v2/devbuilds")
	ctx = context.WithValue(ctx, ctxKeyLarkSenderEmail, "user@example.com")
	ctx = context.WithValue(ctx, ctxKeyServiceAccountToken, tokenpkg.NewSource(filepath.Join(t.TempDir(), "absent")))

	if _, err := runCommandDevbuildTrigger(ctx, []string{
		"--product", "tidb", "--version", "v8.5.0", "--gitRef", "branch/master",
	}); err != nil {
		t.Fatalf("runCommandDevbuildTrigger() error = %v", err)
	}
	if present {
		t.Fatalf("Authorization was sent without a token: %q", gotAuth)
	}
}
