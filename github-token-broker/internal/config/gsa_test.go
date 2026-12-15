package config

import (
	"os"
	"path/filepath"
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
