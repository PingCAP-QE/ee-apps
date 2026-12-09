package authz

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/PingCAP-QE/ee-apps/shared/go/identity"
	tibuildidentity "github.com/PingCAP-QE/ee-apps/tibuild/pkg/identity"
	"github.com/stretchr/testify/assert"
)

func TestDecideReadIsAlwaysAllowed(t *testing.T) {
	for _, mode := range []Mode{ModeOff, ModeObserve, ModeEnforce} {
		p := Policy{Mode: mode, AllowPrincipals: nil}
		d := p.Decide(identity.User{}, false, ActionRead)
		assert.True(t, d.Allowed, "mode %s must not block reads", mode)
	}
}

func TestDecideMutationNeedsPrincipal(t *testing.T) {
	p := Policy{Mode: ModeEnforce, AllowPrincipals: []string{"*@pingcap.com"}}
	d := p.Decide(identity.User{}, false, ActionMutate)
	assert.False(t, d.Allowed)
	assert.True(t, d.Enforced)
	assert.Equal(t, "no authenticated principal", d.Reason)
}

func TestDecideObserveDoesNotEnforce(t *testing.T) {
	p := Policy{Mode: ModeObserve, AllowPrincipals: []string{"*@pingcap.com"}}
	d := p.Decide(identity.User{}, false, ActionMutate)
	assert.False(t, d.Allowed)
	assert.False(t, d.Enforced, "observe mode records the decision without blocking")
	assert.False(t, d.Denied())
}

func TestDecideOffAllowsLegacyTraffic(t *testing.T) {
	p := Policy{Mode: ModeOff}
	d := p.Decide(identity.User{}, false, ActionMutate)
	assert.True(t, d.Allowed)
}

// TestParseMode pins the values an operator may choose. Everything else comes
// back as enforce with an error: the returned mode is safe even when the caller
// ignores the error, which is what keeps a typo from becoming "allow all".
func TestParseMode(t *testing.T) {
	tests := []struct {
		value     string
		want      Mode
		wantErr   bool
		wantUnset bool
	}{
		{value: "off", want: ModeOff},
		{value: "observe", want: ModeObserve},
		{value: "enforce", want: ModeEnforce},
		{value: " Enforce ", want: ModeEnforce},
		{value: "", want: ModeEnforce, wantErr: true, wantUnset: true},
		{value: "   ", want: ModeEnforce, wantErr: true, wantUnset: true},
		{value: "enforcing", want: ModeEnforce, wantErr: true},
		{value: "on", want: ModeEnforce, wantErr: true},
	}
	for _, tc := range tests {
		t.Run(tc.value, func(t *testing.T) {
			got, err := ParseMode(tc.value)
			assert.Equal(t, tc.want, got)
			assert.Equal(t, tc.wantErr, err != nil)
			assert.Equal(t, tc.wantUnset, errors.Is(err, ErrModeUnset))
		})
	}
}

// TestDecideUnreadableModeFailsClosed covers the configuration mistakes the
// scanner reported: an empty mode used to mean off, and a typo such as
// "enforcing" was accepted. Both now deny a mutation.
func TestDecideUnreadableModeFailsClosed(t *testing.T) {
	for _, mode := range []Mode{"", "   ", "enforcing", "on"} {
		p := Policy{Mode: mode, AllowPrincipals: []string{"*@pingcap.com"}}
		d := p.Decide(identity.User{}, false, ActionMutate)
		assert.False(t, d.Allowed, "mode %q must not allow a mutation", mode)
		assert.True(t, d.Enforced, "mode %q must enforce", mode)
		assert.True(t, d.Denied())
	}
}

func TestMiddlewareUnreadableModeDeniesMutations(t *testing.T) {
	for _, mode := range []Mode{"", "enforcing"} {
		next := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusNoContent) })
		handler := LiveMiddleware(func() Policy {
			return Policy{Mode: mode, AllowPrincipals: []string{"*@pingcap.com"}}
		}, next)

		res := httptest.NewRecorder()
		handler.ServeHTTP(res, httptest.NewRequest(http.MethodPost, "/api/v2/devbuilds", nil))
		assert.Equal(t, http.StatusUnauthorized, res.Code, "mode %q must deny a mutation without a principal", mode)
	}
}

func TestPrincipalAllowedPatterns(t *testing.T) {
	tests := []struct {
		name     string
		allowed  []string
		email    string
		expected bool
	}{
		{"exact match", []string{"dev@pingcap.com"}, "dev@pingcap.com", true},
		{"exact match is case insensitive", []string{"Dev@PingCAP.com"}, "dev@pingcap.com", true},
		{"domain glob", []string{"*@pingcap.com"}, "anyone@pingcap.com", true},
		{"domain glob does not cross domains", []string{"*@pingcap.com"}, "someone@example.com", false},
		{"empty list allows nobody", nil, "dev@pingcap.com", false},
		{"blank pattern is ignored", []string{"  "}, "dev@pingcap.com", false},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			p := Policy{Mode: ModeEnforce, AllowPrincipals: tc.allowed}
			got := p.principalAllowed(identity.User{Email: tc.email})
			assert.Equal(t, tc.expected, got)
		})
	}
}

func TestMiddlewareEnforcesOnMutation(t *testing.T) {
	p := Policy{Mode: ModeEnforce, AllowPrincipals: []string{"*@pingcap.com"}}
	next := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusNoContent) })

	handler := tibuildidentity.NewFallbackMiddleware(tibuildidentity.Headers{}, tibuildidentity.Policy{})(p.Middleware(next))

	req := httptest.NewRequest(http.MethodPost, "/api/v2/publish/tiup/publish-request-single", nil)
	req.Header.Set(tibuildidentity.DefaultUserEmailHeader, "attacker@example.com")
	res := httptest.NewRecorder()
	handler.ServeHTTP(res, req)

	assert.Equal(t, http.StatusUnauthorized, res.Code, "untrusted headers leave the request without a principal")
}

func TestMiddlewareAllowsAllowlistedServicePrincipal(t *testing.T) {
	p := Policy{Mode: ModeEnforce, AllowPrincipals: []string{"tibuild-v2@pingcap.com"}}
	next := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusNoContent) })
	handler := tibuildidentity.NewFallbackMiddleware(tibuildidentity.Headers{}, tibuildidentity.Policy{ServiceIdentity: "tibuild-v2@pingcap.com"})(p.Middleware(next))

	res := httptest.NewRecorder()
	handler.ServeHTTP(res, httptest.NewRequest(http.MethodPost, "/api/v2/devbuilds", nil))
	assert.Equal(t, http.StatusNoContent, res.Code)
}

func TestMiddlewareDeniesPrincipalOutsideAllowlist(t *testing.T) {
	p := Policy{Mode: ModeEnforce, AllowPrincipals: []string{"*@pingcap.com"}}
	next := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusNoContent) })
	handler := tibuildidentity.NewFallbackMiddleware(tibuildidentity.Headers{}, tibuildidentity.Policy{
		TrustHeaders:    true,
		ServiceIdentity: "someone@example.com",
	})(p.Middleware(next))

	req := httptest.NewRequest(http.MethodPut, "/api/v2/devbuilds/1", nil)
	req.Header.Set(tibuildidentity.DefaultUserEmailHeader, "attacker@example.com")
	res := httptest.NewRecorder()
	handler.ServeHTTP(res, req)

	assert.Equal(t, http.StatusForbidden, res.Code)
}

func TestMiddlewareObservePassesThrough(t *testing.T) {
	p := Policy{Mode: ModeObserve, AllowPrincipals: []string{"*@pingcap.com"}}
	next := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusNoContent) })
	handler := p.Middleware(next)

	res := httptest.NewRecorder()
	handler.ServeHTTP(res, httptest.NewRequest(http.MethodPost, "/api/v2/devbuilds", nil))
	assert.Equal(t, http.StatusNoContent, res.Code)
}

func TestActionForMethod(t *testing.T) {
	assert.Equal(t, ActionRead, ActionForMethod(http.MethodGet))
	assert.Equal(t, ActionRead, ActionForMethod(http.MethodHead))
	assert.Equal(t, ActionMutate, ActionForMethod(http.MethodPost))
	assert.Equal(t, ActionMutate, ActionForMethod(http.MethodPut))
	assert.Equal(t, ActionMutate, ActionForMethod(http.MethodDelete))
}

// TestLiveMiddlewareReadsThePolicyPerRequest pins the rollout requirement: a
// configuration reload must change the decision without restarting the process.
// Otherwise an operator fills allow_principals from the observe log, and the
// running pods keep enforcing the empty list until something makes them roll.
func TestLiveMiddlewareReadsThePolicyPerRequest(t *testing.T) {
	current := Policy{Mode: ModeEnforce, AllowPrincipals: nil}
	next := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusNoContent) })
	handler := tibuildidentity.NewFallbackMiddleware(tibuildidentity.Headers{}, tibuildidentity.Policy{
		ServiceIdentity: "serviceaccount:chatops-lark:chatops-lark",
	})(LiveMiddleware(func() Policy { return current }, next))

	request := func() int {
		res := httptest.NewRecorder()
		handler.ServeHTTP(res, httptest.NewRequest(http.MethodPost, "/api/v2/devbuilds", nil))
		return res.Code
	}

	assert.Equal(t, http.StatusForbidden, request(), "an empty allowlist denies the mutation")

	current = Policy{Mode: ModeEnforce, AllowPrincipals: []string{"serviceaccount:chatops-lark:chatops-lark"}}
	assert.Equal(t, http.StatusNoContent, request(), "the new allowlist applies without rebuilding the handler")
}

func TestBrowserWriteRequiresAuthzdDecisionForCreate(t *testing.T) {
	browser := identity.User{Email: "alice@pingcap.com", Browser: true}
	for _, tc := range []struct {
		name, path, marker string
		user               identity.User
		check              BrowserCreateCheck
		status             int
	}{
		{"allowed create", "/api/v2/devbuilds", "web", browser, func(context.Context) (bool, error) { return true, nil }, http.StatusNoContent},
		{"marked request denied by authzd", "/api/v2/devbuilds", "web", browser, func(context.Context) (bool, error) { return false, nil }, http.StatusForbidden},
		{"authzd unavailable", "/api/v2/devbuilds", "web", browser, func(context.Context) (bool, error) { return false, errors.New("authzd down") }, http.StatusServiceUnavailable},
		{"authzd not configured", "/api/v2/devbuilds", "web", browser, nil, http.StatusForbidden},
		{"browser rerun", "/api/v2/devbuilds/42/rerun", "web", browser, func(context.Context) (bool, error) { return true, nil }, http.StatusForbidden},
		{"asserted identity", "/api/v2/devbuilds", "web", identity.User{Email: "alice@pingcap.com"}, nil, http.StatusForbidden},
		{"machine write", "/api/v2/devbuilds", "", identity.User{Email: "serviceaccount:ee-cd:publisher", Service: true}, nil, http.StatusNoContent},
	} {
		t.Run(tc.name, func(t *testing.T) {
			handler := Policy{
				Mode:               ModeEnforce,
				AllowPrincipals:    []string{"serviceaccount:ee-cd:publisher"},
				CheckBrowserCreate: tc.check,
			}.Middleware(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				assert.Equal(t, tc.user.Browser, BrowserCreatePermitted(r.Context()))
				w.WriteHeader(http.StatusNoContent)
			}))
			r := httptest.NewRequest(http.MethodPost, tc.path, nil)
			r.Header.Set("X-Tibuild-Client", tc.marker)
			w := httptest.NewRecorder()
			handler.ServeHTTP(w, r.WithContext(identity.WithUser(r.Context(), tc.user)))
			assert.Equal(t, tc.status, w.Code)
		})
	}
}
