package impl

import (
	"context"
	"net/http"
	"testing"

	"github.com/rs/zerolog"
	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"

	"github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/devbuild"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/authz"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/config"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/identity"
)

func newAuthzTestService(mode authz.Mode) *devbuildsrvc {
	logger := zerolog.Nop()
	s := &devbuildsrvc{logger: &logger}
	s.setAuthorizationMode(string(mode))
	return s
}

// TestAuthorizeBuildMutation pins the rule that replaced the fail-open
// `ok && !EqualFold(...)` condition: a caller without a principal is refused
// once authorization is enforced, and the decision never reads a
// caller-supplied creator.
func TestAuthorizeBuildMutation(t *testing.T) {
	build := &ent.DevBuild{ID: 7, CreatedBy: "owner@pingcap.com"}

	t.Run("automation may act on any build", func(t *testing.T) {
		s := newAuthzTestService(authz.ModeEnforce)
		ctx := identity.WithUser(context.Background(), identity.User{
			Email:   "tcms-tibuild-client@pingcap-testing-account.iam.gserviceaccount.com",
			Service: true,
		})
		require.NoError(t, s.authorizeBuildMutation(ctx, build, "rerun"))
	})

	t.Run("the owner may act on their own build", func(t *testing.T) {
		s := newAuthzTestService(authz.ModeEnforce)
		ctx := identity.WithUser(context.Background(), identity.User{Email: "OWNER@pingcap.com"})
		require.NoError(t, s.authorizeBuildMutation(ctx, build, "rerun"))
	})

	t.Run("a different person is forbidden", func(t *testing.T) {
		s := newAuthzTestService(authz.ModeEnforce)
		ctx := identity.WithUser(context.Background(), identity.User{Email: "someone@pingcap.com"})
		err := s.authorizeBuildMutation(ctx, build, "rerun")
		var forbidden *devbuild.DevBuildForbiddenError
		require.ErrorAs(t, err, &forbidden)
		assert.Equal(t, http.StatusForbidden, forbidden.Code)
	})

	t.Run("a missing principal is refused once enforced", func(t *testing.T) {
		s := newAuthzTestService(authz.ModeEnforce)
		err := s.authorizeBuildMutation(context.Background(), build, "rerun")
		var unauthorized *devbuild.DevBuildUnauthorizedError
		require.ErrorAs(t, err, &unauthorized)
		assert.Equal(t, http.StatusUnauthorized, unauthorized.Code)
	})

	t.Run("a missing principal is only recorded before enforcement", func(t *testing.T) {
		for _, mode := range []authz.Mode{authz.ModeOff, authz.ModeObserve} {
			s := newAuthzTestService(mode)
			require.NoError(t, s.authorizeBuildMutation(context.Background(), build, "rerun"),
				"mode %s must keep the request working during rollout", mode)
		}
	})

	// The scanner's defect: an unset mode used to mean "not enforced", so the
	// ownership check silently disappeared. Both an unset and an unreadable
	// mode now enforce.
	t.Run("an unreadable mode is enforced", func(t *testing.T) {
		for _, mode := range []authz.Mode{"", "  ", "enforcing"} {
			s := newAuthzTestService(mode)
			var unauthorized *devbuild.DevBuildUnauthorizedError
			require.ErrorAs(t, s.authorizeBuildMutation(context.Background(), build, "rerun"), &unauthorized,
				"mode %q must refuse a mutation without a principal", mode)
			assert.Equal(t, http.StatusUnauthorized, unauthorized.Code)
		}
	})
}

// A caller that names a different creator must not pass: that is the fail-open
// condition the old `ok && !EqualFold(...)` check had.
func TestAuthorizeBuildMutationIgnoresClaimedCreator(t *testing.T) {
	s := newAuthzTestService(authz.ModeEnforce)
	build := &ent.DevBuild{ID: 9, CreatedBy: "owner@pingcap.com"}

	// The principal is who authenticated; a createdBy in the payload is not an
	// input to this decision at all.
	ctx := identity.WithUser(context.Background(), identity.User{Email: "attacker@pingcap.com"})
	var forbidden *devbuild.DevBuildForbiddenError
	require.ErrorAs(t, s.authorizeBuildMutation(ctx, build, "rerun"), &forbidden)
}

// A configuration reload must move the decision with it. Observe -> enforce is a
// runtime change (authz.LiveMiddleware reads the same config on every request),
// so a copy captured at construction would let the reload report success while
// build mutations kept the old answer.
func TestAuthorizeBuildMutationFollowsReload(t *testing.T) {
	s := newAuthzTestService(authz.ModeObserve)
	build := &ent.DevBuild{ID: 11, CreatedBy: "owner@pingcap.com"}

	require.NoError(t, s.authorizeBuildMutation(context.Background(), build, "rerun"),
		"observe allows a mutation without a principal")

	s.Reload(&config.Service{Authorization: config.Authorization{Mode: string(authz.ModeEnforce)}})

	var unauthorized *devbuild.DevBuildUnauthorizedError
	require.ErrorAs(t, s.authorizeBuildMutation(context.Background(), build, "rerun"), &unauthorized,
		"enforce must take effect on the next request, not the next restart")
}

// The affordance and the API must agree: automation sees canRerun for a build it
// did not create because it is allowed to rerun it.
func TestApplyPermissionsMatchesAuthorizeBuildMutation(t *testing.T) {
	s := newAuthzTestService(authz.ModeEnforce)
	build := &devbuild.DevBuild{
		Meta:   &devbuild.DevBuildMeta{CreatedBy: "owner@pingcap.com"},
		Status: &devbuild.DevBuildStatus{Status: "SUCCESS"},
	}

	serviceCtx := identity.WithUser(context.Background(), identity.User{
		Email:   "tcms-tibuild-client@pingcap-testing-account.iam.gserviceaccount.com",
		Service: true,
	})
	s.applyPermissions(serviceCtx, build)
	assert.True(t, build.Permissions.CanRerun)

	strangerCtx := identity.WithUser(context.Background(), identity.User{Email: "someone@pingcap.com"})
	s.applyPermissions(strangerCtx, build)
	assert.False(t, build.Permissions.CanRerun)

	ownerCtx := identity.WithUser(context.Background(), identity.User{Email: "OWNER@pingcap.com"})
	s.applyPermissions(ownerCtx, build)
	assert.True(t, build.Permissions.CanRerun)
}
