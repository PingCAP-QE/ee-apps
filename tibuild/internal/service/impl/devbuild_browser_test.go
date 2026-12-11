package impl

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/stretchr/testify/require"
	goahttp "goa.design/goa/v3/http"

	"github.com/PingCAP-QE/ee-apps/shared/go/identity"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/devbuild"
	devbuildsvr "github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/http/devbuild/server"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/config"
)

func TestBrowserCreateValidationAndOwnership(t *testing.T) {
	env := newAllowlistTestEnv(t, []string{"pingcap/*"}, nil)
	image := "ghcr.io/pingcap-qe/ci/builder@sha256:" + strings.Repeat("a", 64)
	env.service.builderImageAllowlist = []string{"ghcr.io/pingcap-qe/ci"}
	ctx := identity.WithUser(t.Context(), identity.User{Email: "alice@pingcap.com", Browser: true})
	spec := devbuild.DevBuildSpec{
		Product: "tidb", Edition: "community", Platform: "linux/amd64", GitRef: "branch/master",
	}
	options := env.service.currentProducts().capability("tidb")
	require.Equal(t, []string{"pingcap/tidb"}, options.Repositories)
	require.Empty(t, options.BuilderImages)

	for _, tc := range []struct {
		name, field string
		change      func(*devbuild.DevBuildSpec)
	}{
		{"unknown product", "product", func(spec *devbuild.DevBuildSpec) { spec.Product = "unknown" }},
		{"unsupported edition", "edition", func(spec *devbuild.DevBuildSpec) { spec.Edition = "experiment" }},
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

func TestDevBuildCapabilitiesAndCreateEditionValidation(t *testing.T) {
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
	products := env.service.currentProducts()
	require.Contains(t, products.capability("pd").Editions, "enterprise")
	require.Contains(t, products.capability("tikv").Editions, "experiment")
	require.Equal(t, []string{"pingcap/ticse", "tidbcloud/cloud-storage-engine"}, products.capability("tikv").EditionRepositories["nextgen"])
	require.Contains(t, products.capability("ticdc").Editions, "nextgen")
	require.Contains(t, products.capability("dm").Editions, "nextgen")
	require.Equal(t, linuxPlatforms, products.capability("tiflash").EditionPlatforms["enterprise"])
	require.Equal(t, []string{"community"}, products.capability("tidb-cse").Editions)

	listener, event := newCloudEventRecordingServer(t)
	env.service.tektonCloudEventClient, err = newTektonCloudEventClient(listener.URL, "", env.service.logger)
	require.NoError(t, err)
	mux := goahttp.NewMuxer()
	devbuildsvr.Mount(mux, devbuildsvr.New(devbuild.NewEndpoints(env.service), mux, goahttp.RequestDecoder, goahttp.ResponseEncoder, nil, nil))
	ctx := identity.WithUser(t.Context(), identity.User{Email: "alice@pingcap.com", Browser: true})

	post := func(ctx context.Context, path, body string) *httptest.ResponseRecorder {
		t.Helper()
		request := httptest.NewRequestWithContext(ctx, http.MethodPost, path, strings.NewReader(body))
		request.Header.Set("Content-Type", "application/json")
		response := httptest.NewRecorder()
		mux.ServeHTTP(response, request)
		return response
	}

	path := devbuildsvr.CreateDevbuildPath()
	response := post(ctx, path, `{"request":{"product":"tiflash","edition":"enterprise","platform":"darwin/arm64","gitRef":"branch/master"}}`)
	require.Equal(t, http.StatusBadRequest, response.Code, response.Body.String())
	require.Contains(t, response.Body.String(), `"field":"platform"`)
	require.Zero(t, env.count(t))

	response = post(ctx, path, `{"request":{"product":"tidb","edition":"enterprise-without-plugins","platform":"linux/amd64","gitRef":"branch/master"}}`)
	require.Equal(t, http.StatusOK, response.Code, response.Body.String())
	require.Contains(t, response.Body.String(), `"edition":"enterprise-without-plugins"`)
	require.Equal(t, "enterprise-without-plugins", event().header.Get("Ce-ParamProfile"))

	machine := identity.WithUser(t.Context(), identity.User{Email: "release@pingcap.com", Service: true})
	response = post(machine, path, `{"createdBy":"release@pingcap.com","request":{"product":"tidb","edition":"enterprise-without-plugins","platform":"linux/amd64","gitRef":"branch/master","pluginGitRef":"branch/master"}}`)
	require.Equal(t, http.StatusBadRequest, response.Code, response.Body.String())
	require.Contains(t, response.Body.String(), `"field":"pluginGitRef"`)
	response = post(machine, path, `{"createdBy":"release@pingcap.com","request":{"product":"tikv","edition":"next-gen","platform":"linux/amd64","githubRepo":"tikv/tikv","gitRef":"branch/master"}}`)
	require.Equal(t, http.StatusBadRequest, response.Code, response.Body.String())
	require.Contains(t, response.Body.String(), `"field":"edition"`)
	response = post(machine, path, `{"createdBy":"release@pingcap.com","request":{"product":"tikv","edition":"next-gen","platform":"linux/amd64","githubRepo":"tidbcloud/cloud-storage-engine","gitRef":"branch/master"}}`)
	require.Equal(t, http.StatusOK, response.Code, response.Body.String())
	require.Contains(t, response.Body.String(), `"edition":"nextgen"`)
	require.Equal(t, "nextgen", event().header.Get("Ce-ParamProfile"))

	env.service.Reload(&config.Service{
		DevBuild: config.DevBuild{Products: map[string]config.DevBuildProduct{
			"tidb": {Repo: "pingcap/tidb", Editions: []config.DevBuildEdition{
				{ID: "enterprise", Label: "Internal Enterprise", Platforms: []string{LinuxArm64}, PluginGitRef: true},
			}},
			"tidb-cse": {Repo: "tidbcloud/tidb-cse", Editions: []config.DevBuildEdition{
				{ID: "enterprise", Label: "Internal Enterprise"},
				{ID: "community", Label: "Serverless"},
			}},
		}},
	})
	request := httptest.NewRequestWithContext(ctx, http.MethodGet, devbuildsvr.CapabilitiesDevbuildPath(), nil)
	response = httptest.NewRecorder()
	mux.ServeHTTP(response, request)
	require.Equal(t, http.StatusOK, response.Code, response.Body.String())
	var afterReload devbuild.DevBuildCapabilities
	require.NoError(t, json.Unmarshal(response.Body.Bytes(), &afterReload))
	byProduct := make(map[string]*devbuild.DevBuildProductCapability)
	for _, product := range afterReload.Products {
		byProduct[product.ID] = product
	}
	tidb := byProduct["tidb"]
	require.NotNil(t, tidb)
	require.Equal(t, []string{"enterprise"}, tidb.Editions)
	require.Equal(t, "enterprise", tidb.DefaultEdition)
	require.Equal(t, LinuxArm64, tidb.DefaultPlatform)
	require.Equal(t, "Internal Enterprise", tidb.EditionLabels["enterprise"])
	require.Equal(t, []string{LinuxArm64}, tidb.EditionPlatforms["enterprise"])
	require.Equal(t, []string{"enterprise"}, tidb.PluginEditions)
	serverless := byProduct["tidb-cse"]
	require.NotNil(t, serverless)
	require.Equal(t, []string{"community"}, serverless.Editions)
	require.Equal(t, "Serverless", serverless.EditionLabels["community"])
	for _, caller := range []struct {
		ctx  context.Context
		path string
	}{{ctx, path}, {machine, path}, {machine, path + "?dryrun=true"}} {
		response = post(caller.ctx, caller.path, `{"createdBy":"release@pingcap.com","request":{"product":"tidb","edition":"enterprise-without-plugins","platform":"linux/amd64","gitRef":"branch/master"}}`)
		require.Equal(t, http.StatusBadRequest, response.Code, response.Body.String())
		require.Contains(t, response.Body.String(), `"field":"edition"`)
	}
	require.Equal(t, 2, env.count(t))
}
