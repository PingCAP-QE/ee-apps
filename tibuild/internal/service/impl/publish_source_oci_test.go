package impl

import (
	"testing"

	"github.com/stretchr/testify/require"

	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/config"
)

// Explicit publish requests must select a permitted repository, including on
// registries that host multiple tenants.
func TestValidateTiUPOCIPublishSource(t *testing.T) {
	tests := []struct {
		name    string
		allowed []string
		source  string
		wantErr string
	}{
		{
			name:    "an empty allowlist disables the source",
			source:  "registry.example.com/pingcap/tidb:v8.5.0",
			wantErr: "oci publish sources are disabled",
		},
		{
			name:    "an exact host passes",
			allowed: []string{"registry.example.com"},
			source:  "registry.example.com/pingcap/tidb:v8.5.0",
		},
		{
			name:    "caller digests cannot replace a tag",
			allowed: []string{"REGISTRY.example.com"},
			source:  "registry.example.com/pingcap/tidb@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
			wantErr: "must use a tag",
		},
		{
			name:    "a bare GAR host cannot grant every tenant",
			allowed: []string{"us-docker.pkg.dev", "*.pkg.dev", "us-docker.pkg.dev/pingcap-testing-account"},
			source:  "us-docker.pkg.dev/pingcap-testing-account/hub/pingcap/tidb:v8.5.0",
			wantErr: "is not in publish.oci_source_allowed_hosts",
		},
		{
			name:    "a wildcard covers subdomains",
			allowed: []string{"*.example.com"},
			source:  "registry.example.com/team/app:v1.0.0",
		},
		{
			name:    "a wildcard does not cover the bare domain",
			allowed: []string{"*.example.com"},
			source:  "example.com/team/app:v1.0.0",
			wantErr: "is not in publish.oci_source_allowed_hosts",
		},
		{
			name:    "a wildcard does not cover a look-alike host",
			allowed: []string{"*.example.com"},
			source:  "evilexample.com/team/app:v1.0.0",
			wantErr: "is not in publish.oci_source_allowed_hosts",
		},
		{
			name:    "another registry is refused",
			allowed: []string{"registry.example.com"},
			source:  "evil.example.com/pingcap/tidb:v8.5.0",
			wantErr: "is not in publish.oci_source_allowed_hosts",
		},
		{
			name:    "a bare name normalizes to docker.io",
			allowed: []string{"docker.io"},
			source:  "library/alpine:latest",
		},
		{
			name:    "a URL is not an OCI reference",
			allowed: []string{"registry.example.com"},
			source:  "https://registry.example.com/pingcap/tidb:v8.5.0",
			wantErr: "must be an OCI reference",
		},
		{
			name:    "an empty source is refused",
			allowed: []string{"registry.example.com"},
			source:  "  ",
			wantErr: "artifact_url is required",
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			err := validateTiUPOCIPublishSource(tc.allowed, tc.source)
			if tc.wantErr == "" {
				require.NoError(t, err)
				return
			}
			require.ErrorContains(t, err, tc.wantErr)
		})
	}
}

// The execution-time check dispatches on the source type, so a stored row is
// judged by the same policy its route applied when the request arrived.
func TestValidateTiUPPublishStepSource(t *testing.T) {
	cfg := config.Publish{
		OCISourceAllowedHosts: []string{"registry.example.com"},
		HTTPSourceAllowedHosts: []string{
			"builds.pingcap.net",
		},
	}

	tests := []struct {
		name    string
		payload TiUPStepPayload
		wantErr string
	}{
		{
			name: "a rule-planned step has no caller source to check",
			payload: TiUPStepPayload{
				ArtifactURL: "evil.example.com/pingcap/tidb/package:v8.5.6_linux_amd64",
			},
		},
		{
			name: "an allowed oci source passes",
			payload: TiUPStepPayload{
				SourceType:  "oci",
				ArtifactURL: "registry.example.com/pingcap/tidb:v8.5.6",
			},
		},
		{
			name: "an oci source outside the allowlist is refused",
			payload: TiUPStepPayload{
				SourceType:  "oci",
				ArtifactURL: "evil.example.com/pingcap/tidb:v8.5.6",
			},
			wantErr: "is not in publish.oci_source_allowed_hosts",
		},
		{
			name: "an allowed http source passes",
			payload: TiUPStepPayload{
				SourceType: "http",
				SourceURL:  "https://builds.pingcap.net/tidb.tar.gz",
			},
		},
		{
			name: "an http source outside the allowlist is refused",
			payload: TiUPStepPayload{
				SourceType: "http",
				SourceURL:  "https://evil.example.com/tidb.tar.gz",
			},
			wantErr: "is not in publish.http_source_allowed_hosts",
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			err := validateTiUPPublishStepSource(cfg, tc.payload)
			if tc.wantErr == "" {
				require.NoError(t, err)
				return
			}
			require.ErrorContains(t, err, tc.wantErr)
		})
	}
}
