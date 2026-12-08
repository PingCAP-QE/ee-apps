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

func newWebTestAPI(service *webBuildService) http.Handler {
	mux := goahttp.NewMuxer()
	server := devbuildsvr.New(devbuild.NewEndpoints(service), mux, goahttp.RequestDecoder, goahttp.ResponseEncoder, nil, nil)
	devbuildsvr.Mount(mux, server)
	mux.Handle(http.MethodGet, "/healthz", http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusNoContent)
	}))
	return mux
}

func TestWebRoutes(t *testing.T) {
	index := `<!doctype html><base href="/tibuild/"><title>TiBuild</title>`
	files := fstest.MapFS{
		"index.html":              {Data: []byte(`<!doctype html><base href="./"><title>TiBuild</title>`)},
		"assets/index-fixture.js": {Data: []byte("export {};")},
	}
	handler := serveWeb(http.NotFoundHandler(), files, "")
	for _, prefix := range []string{"", "/tibuild"} {
		for _, path := range []string{"/", "/builds", "/builds/42"} {
			t.Run("page"+prefix+path, func(t *testing.T) {
				response := requestWeb(handler, http.MethodGet, prefix+path)
				require.Equal(t, http.StatusOK, response.Code)
				require.Equal(t, index, response.Body.String())
				require.Equal(t, "no-cache", response.Header().Get("Cache-Control"))
			})
		}

		response := requestWeb(handler, http.MethodHead, prefix+"/builds/42")
		require.Equal(t, http.StatusOK, response.Code)
		require.Empty(t, response.Body.String())

		response = requestWeb(handler, http.MethodGet, prefix+"/assets/index-fixture.js")
		require.Equal(t, http.StatusOK, response.Code)
		require.Equal(t, "export {};", response.Body.String())
		require.Contains(t, response.Header().Get("Cache-Control"), "immutable")

		for _, path := range []string{"/assets/missing.js", "/assets/", "/builds/new", "/builds/42/rerun"} {
			response = requestWeb(handler, http.MethodGet, prefix+path)
			require.Equal(t, http.StatusNotFound, response.Code, prefix+path)
			require.NotContains(t, response.Body.String(), index)
		}
	}
}

func TestWebPreservesExistingAPIRoutes(t *testing.T) {
	const devBuildPath = "/api/v2/devbuilds"
	service := &webBuildService{}
	api := newWebTestAPI(service)
	files := fstest.MapFS{"index.html": {Data: []byte(`<base href="./">`)}}
	handler := serveWeb(api, files, "")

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

	withoutAssets := serveWeb(api, nil, "")
	require.Equal(t, http.StatusNotFound, requestWeb(withoutAssets, http.MethodGet, "/tibuild/builds/42").Code)
	require.Equal(t, http.StatusOK, requestWeb(withoutAssets, http.MethodGet, devBuildPath+"/42").Code)
}

func TestWebBuiltAssets(t *testing.T) {
	files := os.DirFS("kodata")
	if _, err := fs.Stat(files, "index.html"); os.IsNotExist(err) {
		t.Skip("npm run build:ko has not been run")
	} else {
		require.NoError(t, err)
	}
	for _, mount := range []string{"", "/tibuild", "/engineering/tools/tibuild"} {
		t.Run(mount+"/", func(t *testing.T) {
			handler := serveWeb(newWebTestAPI(&webBuildService{}), files, mount+"/")
			for _, path := range []string{"/builds/42", mount + "/builds/42"} {
				index := requestWeb(handler, http.MethodGet, path)
				require.Equal(t, http.StatusOK, index.Code)
				require.Contains(t, index.Body.String(), `<base href="`+mount+`/"`)
				assets := regexp.MustCompile(`"\.(/assets/[^"]+)"`).FindAllStringSubmatch(index.Body.String(), -1)
				require.GreaterOrEqual(t, len(assets), 2, "the index must reference its compiled script and stylesheet")
				for _, asset := range assets {
					response := requestWeb(handler, http.MethodGet, mount+asset[1])
					require.Equal(t, http.StatusOK, response.Code, asset[1])
					require.NotEmpty(t, response.Body.Bytes())
				}
			}
			response := requestWeb(handler, http.MethodGet, "/api/v2/devbuilds/42")
			require.Equal(t, http.StatusOK, response.Code)
			require.Contains(t, response.Body.String(), `"id":42`)
			if mount != "" {
				require.Equal(t, http.StatusNotFound, requestWeb(handler, http.MethodGet, mount+"/api/v2/devbuilds/42").Code)
			}
		})
	}
}

func requestWeb(handler http.Handler, method, path string) *httptest.ResponseRecorder {
	response := httptest.NewRecorder()
	handler.ServeHTTP(response, httptest.NewRequest(method, path, nil))
	return response
}
