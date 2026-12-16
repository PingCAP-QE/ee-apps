package config

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestGSAURLIsOptionalAndHTTPSOnly(t *testing.T) {
	path := filepath.Join(t.TempDir(), "config.yaml")
	base := `github:
  app_id: 1
  private_key_path: /key.pem
policy:
  rules:
    - caller: {namespace: ci, service_account: checkout}
      allow:
        - owner: org
          repositories: ["*"]
          max_permissions: {contents: read}
`
	for _, tc := range []struct {
		url   string
		valid bool
	}{{"", true}, {"https://gsa.example.com:8443", true}, {"http://gsa.example.com", false}, {"https://user:password@gsa.example.com", false}, {"https://gsa.example.com/path", false}, {"https://gsa.example.com?key=value", false}} {
		os.WriteFile(path, []byte(base+"gsa:\n  url: \""+tc.url+"\"\n  ca_file: /not/read/unless/delegating\n"), 0600)
		_, err := Load(path)
		if (err == nil) != tc.valid {
			t.Errorf("url %q valid %v, error %v", tc.url, tc.valid, err)
		}
	}
}

func TestGSARepositoryPatternConfig(t *testing.T) {
	for _, tc := range []struct {
		name, setting string
		invalid       bool
	}{
		{name: "omitted"},
		{name: "empty", setting: "repository_patterns: []"},
		{name: "null", setting: "repository_patterns: null"},
		{name: "prefix", setting: "repository_patterns: ['example-org/tidb-gsa-*']"},
		{name: "infix", setting: "repository_patterns: ['example-org/*-gsa-*']"},
		{name: "exact", setting: "repository_patterns: ['example-org/private-fork']"},
		{name: "missing owner", setting: "repository_patterns: ['tidb-gsa-*']", invalid: true},
		{name: "missing repository", setting: "repository_patterns: ['example-org/']", invalid: true},
		{name: "blank", setting: "repository_patterns: [' ']", invalid: true},
		{name: "extra path", setting: "repository_patterns: ['example-org/repo/path']", invalid: true},
		{name: "invalid pattern", setting: "repository_patterns: ['example-org/repo[']", invalid: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			_, err := Load(writeConfig(t, minimalConfig+"\ngsa:\n  url: https://gsa.example.com\n  "+tc.setting+"\n"))
			if (err != nil) != tc.invalid {
				t.Fatalf("Load error=%v, want invalid=%t", err, tc.invalid)
			}
			if err != nil && !strings.Contains(err.Error(), "repository_patterns") {
				t.Fatalf("unexpected validation failure: %v", err)
			}
		})
	}
}
