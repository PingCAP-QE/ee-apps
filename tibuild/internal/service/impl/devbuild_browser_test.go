package impl

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/stretchr/testify/require"
	goahttp "goa.design/goa/v3/http"

	"github.com/PingCAP-QE/ee-apps/shared/go/identity"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/devbuild"
	devbuildsvr "github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/http/devbuild/server"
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
		{"plugin-free enterprise with a plugin ref", "pluginGitRef", func(spec *devbuild.DevBuildSpec) {
			spec.Edition = "enterprise-without-plugins"
			spec.PluginGitRef = new("tag/v1")
		}},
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

func TestBrowserCreateArtifactProfiles(t *testing.T) {
	env := newAllowlistTestEnv(t, []string{"pingcap/*", "tikv/*", "tidbcloud/*"}, map[string]string{
		"tidb": "pingcap/tidb", "pd": "tikv/pd", "tikv": "tikv/tikv", "tiflash": "pingcap/tiflash",
		"ticdc": "pingcap/ticdc", "dm": "pingcap/tiflow", "tidb-cse": "tidbcloud/tidb-cse",
	})
	linuxPlatforms := []string{"linux", LinuxAmd64, LinuxArm64}
	capabilities, err := env.service.Capabilities(t.Context())
	require.NoError(t, err)
	for _, product := range capabilities.Products {
		require.Equal(t, "community", product.DefaultEdition, product.ID)
	}
	require.Contains(t, env.service.productCapability("pd").Editions, "enterprise")
	require.Contains(t, env.service.productCapability("tikv").Editions, "experiment")
	require.Contains(t, env.service.productCapability("ticdc").Editions, "nextgen")
	require.Contains(t, env.service.productCapability("dm").Editions, "nextgen")
	require.Equal(t, linuxPlatforms, env.service.productCapability("tiflash").EditionPlatforms["enterprise"])
	require.Equal(t, []string{"community"}, env.service.productCapability("tidb-cse").Editions)

	listener, event := newCloudEventRecordingServer(t)
	env.service.tektonCloudEventClient, err = newTektonCloudEventClient(listener.URL, "", env.service.logger)
	require.NoError(t, err)
	mux := goahttp.NewMuxer()
	devbuildsvr.Mount(mux, devbuildsvr.New(devbuild.NewEndpoints(env.service), mux, goahttp.RequestDecoder, goahttp.ResponseEncoder, nil, nil))
	ctx := identity.WithUser(t.Context(), identity.User{Email: "alice@pingcap.com", Browser: true})

	post := func(body string) *httptest.ResponseRecorder {
		t.Helper()
		request := httptest.NewRequestWithContext(ctx, http.MethodPost, devbuildsvr.CreateDevbuildPath(), strings.NewReader(body))
		request.Header.Set("Content-Type", "application/json")
		response := httptest.NewRecorder()
		mux.ServeHTTP(response, request)
		return response
	}

	response := post(`{"request":{"product":"tiflash","edition":"enterprise","platform":"darwin/arm64","gitRef":"branch/master"}}`)
	require.Equal(t, http.StatusBadRequest, response.Code, response.Body.String())
	require.Contains(t, response.Body.String(), `"field":"platform"`)
	require.Zero(t, env.count(t))

	response = post(`{"request":{"product":"tidb","edition":"enterprise-without-plugins","platform":"linux/amd64","gitRef":"branch/master"}}`)
	require.Equal(t, http.StatusOK, response.Code, response.Body.String())
	require.Contains(t, response.Body.String(), `"edition":"enterprise-without-plugins"`)
	require.Equal(t, "enterprise-without-plugins", event().header.Get("Ce-ParamProfile"))
}
