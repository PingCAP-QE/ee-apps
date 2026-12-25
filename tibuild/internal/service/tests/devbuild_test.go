package impl_test

import (
	"context"
	"net/http"
	"net/http/httptest"
	"os"
	"testing"
	"time"

	"github.com/rs/zerolog"
	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"

	"github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/devbuild"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/impl"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/config"

	// Import SQLite driver
	_ "github.com/mattn/go-sqlite3"
)

type testEnv struct {
	cfg              *config.Service
	cloudEventServer *httptest.Server
	cloudEvents      *cloudEventSink
	github           *fakeGithub
	service          devbuild.Service
}

// setBuildStatus writes a status straight to the store, the way the in-process
// reconciler does. There is no HTTP update method any more, so tests that need a
// terminal build set it through the same path production uses.
func setBuildStatus(t *testing.T, env *testEnv, id int, status string) {
	t.Helper()
	db, err := ent.Open(env.cfg.Store.Driver, env.cfg.Store.DSN)
	require.NoError(t, err)
	defer db.Close()
	_, err = db.DevBuild.UpdateOneID(id).SetStatus(status).SetUpdatedAt(time.Now()).Save(context.Background())
	require.NoError(t, err)
}

func setupTestEnv(t *testing.T, configure ...func(*config.Service)) *testEnv {
	t.Helper()

	// Setup fake cloudevent server
	cloudEvents := &cloudEventSink{}
	cloudEventServer := httptest.NewServer(http.HandlerFunc(cloudEvents.handle))

	// Setup fake GitHub API so tests never reach api.github.com.
	github := newFakeGithub(t)

	// Setup config
	cfg := &config.Service{
		Store: config.Store{
			Driver: "sqlite3",
			DSN:    "file::memory:?cache=shared&_fk=1",
		},
		Tekton: config.Tekton{
			CloudeventEndpoint: cloudEventServer.URL,
		},
		Github: config.Github{
			Token:  "fake-token",
			APIURL: github.server.URL,
		},
		ProductRepoMap: map[string]string{
			"pd": "pingcap/pd",
		},
		ImageMirrorURLMap: map[string]string{
			"server1.test.net": "server2.test.net/new/",
		},
		// These tests drive the service without a principal, so they opt into
		// the legacy mode on purpose. An unset mode is enforce, and the
		// authorization rules themselves are covered by devbuild_authz_test.go.
		Authorization: config.Authorization{Mode: "off"},
	}

	// Let each test adjust the configuration (e.g. the CloudEvent HMAC secret)
	// before the service is built.
	for _, fn := range configure {
		fn(cfg)
	}

	logger := zerolog.New(os.Stdout)
	service := impl.NewDevbuild(&logger, cfg, nil)
	require.NotNil(t, service)

	return &testEnv{
		cfg:              cfg,
		cloudEventServer: cloudEventServer,
		cloudEvents:      cloudEvents,
		github:           github,
		service:          service,
	}
}

func teardownTestEnv(t *testEnv) {
	t.cloudEventServer.Close()
}

func TestDevBuildCRUD(t *testing.T) {
	env := setupTestEnv(t)
	defer teardownTestEnv(env)

	ctx := context.Background()

	t.Run("Create", func(t *testing.T) {
		// Test create with dry run
		createPayload := &devbuild.CreatePayload{
			CreatedBy: stringPtr("test-user"),
			Request: &devbuild.DevBuildSpec{
				Product: "pd",
				Edition: "community",
				Version: stringPtr("v6.1.0"),
				GitRef:  "branch/master",
			},
			Dryrun: true,
		}

		build, err := env.service.Create(ctx, createPayload)
		require.NoError(t, err)
		assert.NotNil(t, build)
		assert.Equal(t, "pd", build.Spec.Product)
		assert.Equal(t, "community", build.Spec.Edition)
		require.NotNil(t, build.Spec.Version)
		assert.Equal(t, "v6.1.0", *build.Spec.Version)
	})

	t.Run("Create normalizes legacy next-gen edition", func(t *testing.T) {
		createPayload := &devbuild.CreatePayload{
			CreatedBy: stringPtr("test-user"),
			Request: &devbuild.DevBuildSpec{
				Product: "pd",
				Edition: "next-gen",
				Version: stringPtr("v26.3.1"),
				GitRef:  "branch/master",
			},
			Dryrun: true,
		}

		build, err := env.service.Create(ctx, createPayload)
		require.NoError(t, err)
		assert.Equal(t, "nextgen", build.Spec.Edition)
	})

	t.Run("List", func(t *testing.T) {
		listPayload := &devbuild.ListPayload{
			Page:      1,
			PageSize:  10,
			Sort:      "createdAt",
			Direction: "desc",
		}

		builds, err := env.service.List(ctx, listPayload)
		t.Log("err", err)
		require.NoError(t, err)
		assert.NotNil(t, builds)
	})

	t.Run("Get", func(t *testing.T) {
		// First create a build
		createPayload := &devbuild.CreatePayload{
			CreatedBy: stringPtr("test-user"),
			Request: &devbuild.DevBuildSpec{
				Product: "pd",
				Edition: "community",
				Version: stringPtr("v6.1.0"),
				GitRef:  "branch/master",
			},
			Dryrun: true,
		}

		created, err := env.service.Create(ctx, createPayload)
		require.NoError(t, err)

		// Then get it
		getPayload := &devbuild.GetPayload{
			ID: created.ID,
		}

		build, err := env.service.Get(ctx, getPayload)
		require.NoError(t, err)
		assert.Equal(t, created.ID, build.ID)
	})

}

func TestTriggerBuild(t *testing.T) {
	t.Run("Tekton Engine", func(t *testing.T) {
		env := setupTestEnv(t)
		defer teardownTestEnv(env)

		// Modify the cloud event server to verify it receives the correct request
		receivedRequest := false
		env.cloudEventServer.Config.Handler = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			receivedRequest = true
			// Verify content type and other headers
			assert.Equal(t, "application/json", r.Header.Get("Content-Type"))
			w.WriteHeader(http.StatusOK)
		})

		ctx := context.Background()
		engine := "tekton"
		createPayload := &devbuild.CreatePayload{
			CreatedBy: stringPtr("test-user"),
			Request: &devbuild.DevBuildSpec{
				Product:        "pd",
				Edition:        "community",
				Version:        stringPtr("v6.1.0"),
				GitRef:         "branch/master",
				PipelineEngine: &engine, // Explicitly use tekton engine
			},
			Dryrun: false, // Important: Not dry run to actually trigger the build
		}

		build, err := env.service.Create(ctx, createPayload)
		require.NoError(t, err)
		assert.NotNil(t, build)
		assert.True(t, receivedRequest, "Cloud event request should have been sent")
		assert.Equal(t, devbuild.BuildStatus("PENDING"), build.Status.Status)
		assert.Equal(t, engine, *build.Spec.PipelineEngine)
	})

	t.Run("Default Engine Selection", func(t *testing.T) {
		env := setupTestEnv(t)
		defer teardownTestEnv(env)

		tektonReceived := false

		env.cloudEventServer.Config.Handler = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			tektonReceived = true
			w.WriteHeader(http.StatusOK)
		})

		ctx := context.Background()
		createPayload := &devbuild.CreatePayload{
			CreatedBy: stringPtr("test-user"),
			Request: &devbuild.DevBuildSpec{
				Product: "pd",
				Edition: "community",
				Version: stringPtr("v6.1.0"),
				GitRef:  "branch/master",
				// No engine specified, should use default
			},
			Dryrun: false,
		}

		build, err := env.service.Create(ctx, createPayload)
		require.NoError(t, err)
		assert.NotNil(t, build)

		// Assert the engine and status are as expected (tekton/pending)
		assert.Equal(t, "tekton", *build.Spec.PipelineEngine)
		assert.Equal(t, devbuild.BuildStatus("PENDING"), build.Status.Status)

		assert.True(t, tektonReceived, "the default engine must trigger Tekton")
	})

	t.Run("Jenkins engine is retired", func(t *testing.T) {
		env := setupTestEnv(t)
		defer teardownTestEnv(env)

		ctx := context.Background()
		engine := "jenkins"
		createPayload := &devbuild.CreatePayload{
			CreatedBy: stringPtr("test-user"),
			Request: &devbuild.DevBuildSpec{
				Product:        "pd",
				Edition:        "community",
				Version:        stringPtr("v6.1.0"),
				GitRef:         "branch/master",
				PipelineEngine: &engine,
			},
			Dryrun: false,
		}

		// The generated HTTP layer rejects "jenkins" as an invalid enum value
		// before this point. A direct caller must get the same refusal before a
		// record is written, instead of a PENDING row behind a failed trigger.
		build, err := env.service.Create(ctx, createPayload)
		require.Error(t, err)
		assert.Nil(t, build)
		var badRequest *devbuild.DevBuildBadRequestError
		require.ErrorAs(t, err, &badRequest)
		assert.Contains(t, badRequest.Message, `pipeline engine "jenkins" is not supported`)
	})

	t.Run("Error Handling", func(t *testing.T) {
		env := setupTestEnv(t)
		defer teardownTestEnv(env)

		// Make the servers return errors
		env.cloudEventServer.Config.Handler = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.WriteHeader(http.StatusInternalServerError)
		})

		ctx := context.Background()
		engine := "unknown"
		createPayload := &devbuild.CreatePayload{
			CreatedBy: stringPtr("test-user"),
			Request: &devbuild.DevBuildSpec{
				Product:        "pd",
				Edition:        "community",
				Version:        stringPtr("v6.1.0"),
				GitRef:         "branch/master",
				PipelineEngine: &engine,
			},
			Dryrun: false,
		}

		// The build should be created but with an error status
		_, err := env.service.Create(ctx, createPayload)

		// We expect an error because the cloud event server returns 500
		assert.Error(t, err)

		// Even with a trigger error, we should be able to list the build
		listPayload := &devbuild.ListPayload{
			Page:     1,
			PageSize: 10,
		}

		builds, err := env.service.List(ctx, listPayload)
		require.NoError(t, err)
		assert.GreaterOrEqual(t, len(builds), 1)
	})
}

// setPipelineEngine rewrites the stored engine, the way rows written before
// the Jenkins retirement still carry it.
func setPipelineEngine(t *testing.T, env *testEnv, id int, engine string) {
	t.Helper()
	db, err := ent.Open(env.cfg.Store.Driver, env.cfg.Store.DSN)
	require.NoError(t, err)
	defer db.Close()
	_, err = db.DevBuild.UpdateOneID(id).SetPipelineEngine(engine).SetUpdatedAt(time.Now()).Save(context.Background())
	require.NoError(t, err)
}

// Legacy rows keep pipelineEngine=jenkins. Reads must still return them: the
// enum is a request-side check, so relaxing it must not break get/list.
func TestLegacyJenkinsRecordStaysReadable(t *testing.T) {
	env := setupTestEnv(t)
	defer teardownTestEnv(env)

	ctx := context.Background()
	engine := "tekton"
	created, err := env.service.Create(ctx, &devbuild.CreatePayload{
		CreatedBy: stringPtr("test-user"),
		Request: &devbuild.DevBuildSpec{
			Product:        "pd",
			Edition:        "community",
			Version:        stringPtr("v6.1.0"),
			GitRef:         "branch/master",
			PipelineEngine: &engine,
		},
		Dryrun: true,
	})
	require.NoError(t, err)
	setPipelineEngine(t, env, created.ID, "jenkins")

	got, err := env.service.Get(ctx, &devbuild.GetPayload{ID: created.ID})
	require.NoError(t, err)
	require.NotNil(t, got.Spec.PipelineEngine)
	assert.Equal(t, "jenkins", *got.Spec.PipelineEngine)

	// The store is shared across tests, so find this row instead of trusting
	// its position in the page.
	list, err := env.service.List(ctx, &devbuild.ListPayload{Page: 1, PageSize: 50})
	require.NoError(t, err)
	var listed *devbuild.DevBuild
	for _, b := range list {
		if b.ID == got.ID {
			listed = b
		}
	}
	require.NotNil(t, listed, "legacy row missing from list")
	assert.Equal(t, "jenkins", *listed.Spec.PipelineEngine)
}

func TestDevBuildRerun(t *testing.T) {
	t.Run("Tekton engine", func(t *testing.T) {
		engine := "tekton"
		env := setupTestEnv(t)
		defer teardownTestEnv(env)

		ctx := context.Background()

		// First create a build
		createPayload := &devbuild.CreatePayload{
			CreatedBy: stringPtr("test-user"),
			Request: &devbuild.DevBuildSpec{
				Product:        "pd",
				Edition:        "community",
				Version:        stringPtr("v6.1.0"),
				GitRef:         "branch/master",
				PipelineEngine: &engine,
			},
			Dryrun: false,
		}

		created, err := env.service.Create(ctx, createPayload)
		require.NoError(t, err)
		setBuildStatus(t, env, created.ID, "SUCCESS")

		// Then rerun it
		rerunPayload := &devbuild.RerunPayload{Scenario: "dev",
			ID: created.ID,
		}

		rerun, err := env.service.Rerun(ctx, rerunPayload)
		require.NoError(t, err)
		assert.NotEqual(t, created.ID, rerun.ID)
		assert.Equal(t, created.Spec.Product, rerun.Spec.Product)
		assert.Equal(t, created.Spec.Edition, rerun.Spec.Edition)
		assert.Equal(t, created.Spec.Version, rerun.Spec.Version)
	})

}
