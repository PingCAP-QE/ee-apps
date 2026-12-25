package impl_test

import (
	"context"
	"testing"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"

	"github.com/PingCAP-QE/ee-apps/shared/go/identity"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/devbuild"
)

func TestPortalDevBuildIdentityAndCapabilities(t *testing.T) {
	env := setupTestEnv(t)
	defer teardownTestEnv(env)

	aliceCtx := identity.WithUser(context.Background(), identity.User{Email: "alice@pingcap.com"})
	created, err := env.service.Create(aliceCtx, &devbuild.CreatePayload{
		Request: &devbuild.DevBuildSpec{
			Product:  "pd",
			Edition:  "community",
			GitRef:   "branch/master",
			Platform: "linux/amd64",
		},
		Dryrun: true,
	})
	require.NoError(t, err)
	assert.Equal(t, "alice@pingcap.com", created.Meta.CreatedBy)
	assert.Nil(t, created.Spec.Version)

	// A payload createdBy never overrides the authenticated person: the value
	// every ownership check compares against must not be caller-controlled.
	// Automation can still attribute a build because it carries no person.
	explicit := "bob@pingcap.com"
	delegated, err := env.service.Create(aliceCtx, &devbuild.CreatePayload{
		CreatedBy: &explicit,
		Request: &devbuild.DevBuildSpec{
			Product: "pd", Edition: "community", GitRef: "tag/v8.5.0", Platform: "linux",
		},
		Dryrun: true,
	})
	require.NoError(t, err)
	assert.Equal(t, "alice@pingcap.com", delegated.Meta.CreatedBy)

	bobCtx := identity.WithUser(context.Background(), identity.User{Email: "bob@pingcap.com"})

	mine, err := env.service.List(aliceCtx, &devbuild.ListPayload{
		Page: 1, PageSize: 20, Scope: "mine", Sort: "createdAt", Direction: "desc",
	})
	require.NoError(t, err)
	require.Len(t, mine, 2)
	for _, build := range mine {
		assert.Equal(t, "alice@pingcap.com", build.Meta.CreatedBy)
	}

	setBuildStatus(t, env, created.ID, "SUCCESS")
	owned, err := env.service.Get(aliceCtx, &devbuild.GetPayload{ID: created.ID})
	require.NoError(t, err)
	require.NotNil(t, owned.Permissions)
	assert.True(t, owned.Permissions.CanRerun)

	notOwned, err := env.service.Get(bobCtx, &devbuild.GetPayload{ID: created.ID})
	require.NoError(t, err)
	assert.False(t, notOwned.Permissions.CanRerun)
	_, err = env.service.Rerun(bobCtx, &devbuild.RerunPayload{Scenario: "dev", ID: created.ID})
	var forbidden *devbuild.DevBuildForbiddenError
	require.ErrorAs(t, err, &forbidden)
	assert.Equal(t, "Forbidden", forbidden.GoaErrorName())

	capabilities, err := env.service.Capabilities(context.Background())
	require.NoError(t, err)
	require.Len(t, capabilities.Products, 1)
	assert.Equal(t, "pd", capabilities.Products[0].ID)
	assert.Equal(t, []string{"tekton"}, capabilities.PipelineEngines)
}

func TestPortalDevBuildRejectsInvalidGitRef(t *testing.T) {
	env := setupTestEnv(t)
	defer teardownTestEnv(env)

	ctx := identity.WithUser(context.Background(), identity.User{Email: "alice@pingcap.com"})
	_, err := env.service.Create(ctx, &devbuild.CreatePayload{
		Request: &devbuild.DevBuildSpec{
			Product: "pd", Edition: "community", GitRef: "master", Platform: "linux",
		},
		Dryrun: true,
	})
	var badRequest *devbuild.DevBuildBadRequestError
	require.ErrorAs(t, err, &badRequest)
	assert.Equal(t, "BadRequest", badRequest.GoaErrorName())
}

// TestServicePrincipalRerunsRegardlessOfCreator pins the rule that the
// creator-only check protects people, not automation. A machine caller carries a
// service account address while the build records the human it was built for, so
// comparing the two would deny every rerun the moment callers started presenting
// a verified identity. Automation is authorized by the capability check on the
// route instead.
func TestServicePrincipalRerunsRegardlessOfCreator(t *testing.T) {
	env := setupTestEnv(t)
	defer teardownTestEnv(env)

	aliceCtx := identity.WithUser(context.Background(), identity.User{Email: "alice@pingcap.com"})
	created, err := env.service.Create(aliceCtx, &devbuild.CreatePayload{
		Request: &devbuild.DevBuildSpec{
			Product: "pd", Edition: "community", GitRef: "tag/v8.5.0", Platform: "linux",
		},
		Dryrun: true,
	})
	require.NoError(t, err)
	setBuildStatus(t, env, created.ID, "SUCCESS")

	serviceCtx := identity.WithUser(context.Background(), identity.User{
		Email:   "tcms@pingcap-testing-account.iam.gserviceaccount.com",
		Service: true,
	})
	rerun, err := env.service.Rerun(serviceCtx, &devbuild.RerunPayload{Scenario: "dev", ID: created.ID})
	require.NoError(t, err)
	assert.Equal(t, "alice@pingcap.com", rerun.Meta.CreatedBy)
}
