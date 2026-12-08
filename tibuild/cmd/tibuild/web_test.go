package main

import (
	"context"
	"io/fs"
	"net/http"
	"net/http/httptest"
	"os"
	"regexp"
	"testing"
	"testing/fstest"

	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/devbuild"
	devbuildsvr "github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/http/devbuild/server"
	"github.com/stretchr/testify/require"
	goahttp "goa.design/goa/v3/http"
)

type webBuildService struct {
	devbuild.Service
	lastList *devbuild.ListPayload
}

func (s *webBuildService) List(_ context.Context, p *devbuild.ListPayload) ([]*devbuild.DevBuild, error) {
	s.lastList = p
	return []*devbuild.DevBuild{webFixtureBuild(42)}, nil
}

func (*webBuildService) Get(_ context.Context, p *devbuild.GetPayload) (*devbuild.DevBuild, error) {
	if p.ID != 42 {
		return nil, &devbuild.DevBuildNotFoundError{Code: http.StatusNotFound, Message: "build not found"}
	}
	return webFixtureBuild(p.ID), nil
}

func (*webBuildService) Capabilities(context.Context) (*devbuild.DevBuildCapabilities, error) {
	return &devbuild.DevBuildCapabilities{
		Products: []*devbuild.DevBuildProductCapability{{
			ID: "tidb", Label: "TiDB", Editions: []string{"community"}, Platforms: []string{"linux"},
			DefaultEdition: "community", DefaultPlatform: "linux",
		}},
		PipelineEngines: []string{"tekton"}, DefaultPipelineEngine: "tekton",
	}, nil
}

func webFixtureBuild(id int) *devbuild.DevBuild {
	return &devbuild.DevBuild{
		ID: id,
		Meta: &devbuild.DevBuildMeta{
			CreatedBy: "developer@pingcap.com", CreatedAt: "2026-09-02T06:00:00Z", UpdatedAt: "2026-09-02T06:05:00Z",
		},
		Spec:   &devbuild.DevBuildSpec{Product: "tidb", Edition: "community", Platform: "linux", GitRef: "branch/master"},
		Status: &devbuild.DevBuildStatus{Status: "SUCCESS"},
	}
}

func newWebTestAPI(service *webBuildService) goahttp.Muxer {
	mux := goahttp.NewMuxer()
	server := devbuildsvr.New(devbuild.NewEndpoints(service), mux, goahttp.RequestDecoder, goahttp.ResponseEncoder, nil, nil)
	devbuildsvr.Mount(mux, server)
	mux.Handle(http.MethodGet, "/healthz", http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusNoContent)
	}))
	return mux
}

func TestWebRoutes(t *testing.T) {
	index := `<!doctype html><title>TiBuild</title>`
	files := fstest.MapFS{
		"index.html":              {Data: []byte(index)},
		"assets/index-fixture.js": {Data: []byte("export {};")},
		"assets/nested/chunk.js":  {Data: []byte("export {};")},
	}
	mux := goahttp.NewMuxer()
	mountWeb(mux, files)
	for _, path := range []string{"/web", "/web?build=42"} {
		response := requestWeb(mux, http.MethodGet, path)
		require.Equal(t, http.StatusOK, response.Code)
		require.Equal(t, index, response.Body.String())
		require.Equal(t, "no-cache", response.Header().Get("Cache-Control"))

		response = requestWeb(mux, http.MethodHead, path)
		require.Equal(t, http.StatusOK, response.Code)
		require.Empty(t, response.Body.String())
	}

	for _, path := range []string{"/assets/index-fixture.js", "/assets/nested/chunk.js"} {
		response := requestWeb(mux, http.MethodGet, path)
		require.Equal(t, http.StatusOK, response.Code)
		require.Equal(t, "export {};", response.Body.String())
		require.Contains(t, response.Header().Get("Cache-Control"), "immutable")

		response = requestWeb(mux, http.MethodHead, path)
		require.Equal(t, http.StatusOK, response.Code)
		require.Empty(t, response.Body.String())
	}
	for _, path := range []string{"/", "/builds", "/builds/42", "/web/42", "/assets/", "/assets/nested/", "/assets/missing.js"} {
		response := requestWeb(mux, http.MethodGet, path)
		require.Equal(t, http.StatusNotFound, response.Code, path)
		require.NotContains(t, response.Body.String(), index)
	}
}

func TestWebPreservesExistingAPIRoutes(t *testing.T) {
	const devBuildPath = "/api/v2/devbuilds"
	service := &webBuildService{}
	handler := newWebTestAPI(service)
	mountWeb(handler, fstest.MapFS{"index.html": {Data: []byte("<!doctype html>")}})

	response := requestWeb(handler, http.MethodGet, devBuildPath+"?q=branch%2Fmaster&page=2&product=tidb")
	require.Equal(t, http.StatusOK, response.Code)
	require.Contains(t, response.Header().Get("Content-Type"), "application/json")
	require.Contains(t, response.Body.String(), `"id":42`)
	require.Equal(t, 2, service.lastList.Page)
	require.Equal(t, "branch/master", *service.lastList.Q)
	require.Equal(t, "tidb", *service.lastList.Product)

	response = requestWeb(handler, http.MethodGet, devBuildPath+"/42")
	require.Equal(t, http.StatusOK, response.Code)
	require.Contains(t, response.Body.String(), `"gitRef":"branch/master"`)
	response = requestWeb(handler, http.MethodGet, devBuildPath+"/capabilities")
	require.Equal(t, http.StatusOK, response.Code)
	require.Contains(t, response.Body.String(), `"label":"TiDB"`)
	response = requestWeb(handler, http.MethodGet, devBuildPath+"/404")
	require.Equal(t, http.StatusNotFound, response.Code)
	require.Contains(t, response.Header().Get("Content-Type"), "application/json")

	require.Equal(t, http.StatusNotFound, requestWeb(handler, http.MethodGet, "/tibuild"+devBuildPath).Code)
	require.Equal(t, http.StatusNotFound, requestWeb(handler, http.MethodGet, "/tibuild"+devBuildPath+"/42").Code)
	require.Equal(t, http.StatusNoContent, requestWeb(handler, http.MethodGet, "/healthz").Code)
	require.Equal(t, http.StatusNotFound, requestWeb(handler, http.MethodPost, "/tibuild"+devBuildPath).Code)
	require.Equal(t, http.StatusNotFound, requestWeb(handler, http.MethodPost, "/tibuild"+devBuildPath+"/42/rerun").Code)

	withoutAssets := newWebTestAPI(service)
	mountWeb(withoutAssets, nil)
	require.Equal(t, http.StatusNotFound, requestWeb(withoutAssets, http.MethodGet, "/web").Code)
	require.Equal(t, http.StatusOK, requestWeb(withoutAssets, http.MethodGet, devBuildPath+"/42").Code)
}

func TestWebBuiltAssets(t *testing.T) {
	files := os.DirFS("kodata")
	html, err := fs.ReadFile(files, "index.html")
	if os.IsNotExist(err) {
		t.Skip("npm run build:ko has not been run")
	}
	require.NoError(t, err)

	mux := newWebTestAPI(&webBuildService{})
	mountWeb(mux, files)
	assets := regexp.MustCompile(`"\.(/assets/[^"]+)"`).FindAllStringSubmatch(string(html), -1)
	require.GreaterOrEqual(t, len(assets), 2, "the index must reference its compiled script and stylesheet")

	for _, mount := range []string{"", "/tibuild", "/engineering/tools/tibuild"} {
		t.Run(mount+"/", func(t *testing.T) {
			// Simulate the public prefix that the Gateway removes.
			handler := http.StripPrefix(mount, mux)
			index := requestWeb(handler, http.MethodGet, mount+"/web?build=42")
			require.Equal(t, http.StatusOK, index.Code)
			require.Equal(t, html, index.Body.Bytes())
			for _, asset := range assets {
				response := requestWeb(handler, http.MethodGet, mount+asset[1])
				require.Equal(t, http.StatusOK, response.Code, asset[1])
				require.NotEmpty(t, response.Body.Bytes())
			}
			response := requestWeb(handler, http.MethodGet, mount+"/api/v2/devbuilds/42")
			require.Equal(t, http.StatusOK, response.Code)
			require.Contains(t, response.Body.String(), `"id":42`)
		})
	}
}

func requestWeb(handler http.Handler, method, path string) *httptest.ResponseRecorder {
	response := httptest.NewRecorder()
	handler.ServeHTTP(response, httptest.NewRequest(method, path, nil))
	return response
}
