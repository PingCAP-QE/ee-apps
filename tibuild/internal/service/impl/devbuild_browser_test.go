package impl

import (
	"net/http"
	"strings"
	"testing"

	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/devbuild"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/authz"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/config"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/identity"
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
	authorizedCtx := authz.WithBrowserCreatePermission(ctx)
	_, err := env.service.Create(authorizedCtx, &devbuild.CreatePayload{Request: &spec})
	var forbidden *devbuild.DevBuildForbiddenError
	require.ErrorAs(t, err, &forbidden)
	require.Equal(t, http.StatusForbidden, forbidden.Code)
	capabilities, err := env.service.Capabilities(authorizedCtx)
	require.NoError(t, err)
	require.Nil(t, capabilities.CanCreate)

	env.service.browserCreate.Store(&config.BrowserDevBuildCreate{
		Enabled: true,
		Repositories: map[string][]string{
			"tidb": {"pingcap/tidb-staging", "unreviewed/tidb", "pingcap/*"},
		},
		BuilderImages: map[string][]config.BrowserBuilderImage{
			"tidb": {
				{Image: image, Platforms: []string{"linux/amd64"}},
				{Image: "ghcr.io/pingcap-qe/ci/builder:latest", Platforms: []string{"linux/amd64"}},
			},
		},
	})
	capabilities, err = env.service.Capabilities(ctx)
	require.NoError(t, err)
	require.Nil(t, capabilities.CanCreate)
	_, err = env.service.Create(ctx, &devbuild.CreatePayload{Request: &spec})
	require.ErrorAs(t, err, &forbidden)
	require.Equal(t, http.StatusForbidden, forbidden.Code)
	ctx = authorizedCtx
	capabilities, err = env.service.Capabilities(ctx)
	require.NoError(t, err)
	require.NotNil(t, capabilities.CanCreate)
	require.True(t, *capabilities.CanCreate)
	options := env.service.productCapability("tidb", env.service.browserCreate.Load())
	require.Equal(t, []string{"pingcap/tidb", "pingcap/tidb-staging"}, options.Repositories)
	require.Len(t, options.BuilderImages, 1)
	machineCaps, err := env.service.Capabilities(t.Context())
	require.NoError(t, err)
	require.Nil(t, machineCaps.CanCreate)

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
		{"incompatible builder", "builderImg", func(spec *devbuild.DevBuildSpec) {
			spec.Platform, spec.BuilderImg = "linux/arm64", &image
		}},
		{"arbitrary image", "builderImg", func(spec *devbuild.DevBuildSpec) {
			spec.BuilderImg = new("ghcr.io/pingcap-qe/ci/builder@sha256:" + strings.Repeat("b", 64))
		}},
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

	spec.GithubRepo = new("pingcap/tidb-staging")
	spec.Version = new("  v8.5.0-test.1  ")
	spec.BuilderImg = &image
	build, err := env.service.Create(ctx, &devbuild.CreatePayload{
		CreatedBy: new("someone-else@pingcap.com"),
		Request:   &spec,
	})
	require.NoError(t, err)
	require.Equal(t, "alice@pingcap.com", build.Meta.CreatedBy)
	require.Equal(t, "v8.5.0-test.1", derefString(build.Spec.Version))
	require.Equal(t, "pingcap/tidb-staging", derefString(build.Spec.GithubRepo))
	require.Equal(t, 1, env.count(t))
	require.Equal(t, 1, env.events())
}
