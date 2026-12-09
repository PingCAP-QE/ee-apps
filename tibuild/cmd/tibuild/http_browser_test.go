package main

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/authz"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/identity"
	"github.com/stretchr/testify/require"
)

func TestBrowserBuildCapabilitiesUsesTheCurrentCreateDecision(t *testing.T) {
	for _, tc := range []struct {
		name    string
		browser bool
		allowed bool
		err     error
	}{
		{name: "allowed browser", browser: true, allowed: true},
		{name: "denied browser", browser: true},
		{name: "authzd unavailable", browser: true, err: errors.New("unavailable")},
		{name: "machine", allowed: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			called := false
			handler := browserBuildCapabilities(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				require.Equal(t, tc.browser && tc.allowed && tc.err == nil, authz.BrowserCreatePermitted(r.Context()))
				w.WriteHeader(http.StatusOK)
			}), func(context.Context) (bool, error) {
				called = true
				return tc.allowed, tc.err
			})
			r := httptest.NewRequest(http.MethodGet, "/api/v2/devbuilds/capabilities", nil)
			r = r.WithContext(identity.WithUser(r.Context(), identity.User{Email: "developer@example.com", Browser: tc.browser}))
			w := httptest.NewRecorder()
			handler.ServeHTTP(w, r)
			require.Equal(t, http.StatusOK, w.Code)
			require.Equal(t, "private, no-store", w.Header().Get("Cache-Control"))
			require.Equal(t, tc.browser, called)
		})
	}
}
