package impl

import (
	"strings"
	"testing"

	"github.com/PingCAP-QE/ee-apps/shared/go/identity"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/devbuild"
	"github.com/stretchr/testify/require"
)

func TestBrowserCreateValidationAndOwnership(t *testing.T) {
	env := newAllowlistTestEnv(t, []string{"pingcap/*"}, nil)
	image := "ghcr.io/pingcap-qe/ci/builder@sha256:" + strings.Repeat("a", 64)
	env.service.builderImageAllowlist = []string{"ghcr.io/pingcap-qe/ci"}
	ctx := identity.WithUser(t.Context(), identity.User{Email: "alice@pingcap.com", Browser: true})
	spec := devbuild.DevBuildSpec{
		Product: "tidb", Edition: "community", Platform: "linux/amd64", GitRef: "branch/master",
	}
	options := env.service.productCapability("tidb")
	require.Equal(t, []string{"pingcap/tidb"}, options.Repositories)
	require.Empty(t, options.BuilderImages)

	for _, tc := range []struct {
		name, field string
		change      func(*devbuild.DevBuildSpec)
	}{
		{"unknown product", "product", func(spec *devbuild.DevBuildSpec) { spec.Product = "unknown" }},
		{"unsupported edition", "edition", func(spec *devbuild.DevBuildSpec) { spec.Edition = "fips" }},
		{"bad ref", "gitRef", func(spec *devbuild.DevBuildSpec) { spec.GitRef = "branch/release..test" }},
		{"signed PR", "gitRef", func(spec *devbuild.DevBuildSpec) { spec.GitRef = "pull/+42" }},
		{"out of range PR", "gitRef", func(spec *devbuild.DevBuildSpec) { spec.GitRef = "pull/9007199254740992" }},
		{"bad version", "version", func(spec *devbuild.DevBuildSpec) { spec.Version = new("v1\x7ftest") }},
		{"unlisted repo", "githubRepo", func(spec *devbuild.DevBuildSpec) { spec.GithubRepo = new("pingcap/other") }},
		{"community plugin", "pluginGitRef", func(spec *devbuild.DevBuildSpec) { spec.PluginGitRef = new("tag/v1") }},
		{"builder override", "builderImg", func(spec *devbuild.DevBuildSpec) { spec.BuilderImg = &image }},
		{"build env override", "", func(spec *devbuild.DevBuildSpec) { spec.BuildEnv = new("FLAGS=1") }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			request := spec
			tc.change(&request)
			_, err := env.service.Create(ctx, &devbuild.CreatePayload{Request: &request})
			var validation *devbuild.DevBuildBadRequestError
			require.ErrorAs(t, err, &validation)
			require.Equal(t, tc.field, derefString(validation.Field))
		})
	}
	require.Zero(t, env.count(t))
	require.Zero(t, env.events())

	spec.GithubRepo = new("pingcap/tidb")
	spec.Version = new("  v8.5.0-test.1  ")
	build, err := env.service.Create(ctx, &devbuild.CreatePayload{
		CreatedBy: new("someone-else@pingcap.com"),
		Request:   &spec,
	})
	require.NoError(t, err)
	require.Equal(t, "alice@pingcap.com", build.Meta.CreatedBy)
	require.Equal(t, "v8.5.0-test.1", derefString(build.Spec.Version))
	require.Equal(t, "pingcap/tidb", derefString(build.Spec.GithubRepo))
	require.Equal(t, 1, env.count(t))
	require.Equal(t, 1, env.events())
}
