package devbuildauth

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/PingCAP-QE/ee-apps/shared/go/identity"
	authv3 "github.com/envoyproxy/go-control-plane/envoy/service/auth/v3"
	"github.com/stretchr/testify/require"
	rpcstatus "google.golang.org/genproto/googleapis/rpc/status"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
)

type testBrowserCredential struct{}

func (testBrowserCredential) Verify(context.Context, string) (identity.User, error) {
	return identity.User{ID: "user-1", Email: "employee@example.com"}, nil
}

type authzdCheckFunc func(context.Context, *authv3.CheckRequest, ...grpc.CallOption) (*authv3.CheckResponse, error)

func (f authzdCheckFunc) Check(ctx context.Context, req *authv3.CheckRequest, opts ...grpc.CallOption) (*authv3.CheckResponse, error) {
	return f(ctx, req, opts...)
}

func TestBrowserCreateCheckUsesTheGatewayCreateRule(t *testing.T) {
	for _, tc := range []struct {
		name     string
		response *authv3.CheckResponse
		err      error
		allowed  bool
	}{
		{name: "allow", response: &authv3.CheckResponse{
			Status:       &rpcstatus.Status{Code: int32(codes.OK)},
			HttpResponse: &authv3.CheckResponse_OkResponse{OkResponse: &authv3.OkHttpResponse{}},
		}, allowed: true},
		{name: "deny", response: &authv3.CheckResponse{Status: &rpcstatus.Status{Code: int32(codes.PermissionDenied)}}},
		{name: "unavailable", err: errors.New("unavailable")},
		{name: "missing status", response: &authv3.CheckResponse{}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			check := browserCreateCheck(authzdCheckFunc(func(_ context.Context, req *authv3.CheckRequest, _ ...grpc.CallOption) (*authv3.CheckResponse, error) {
				attrs := req.GetAttributes()
				require.Equal(t, map[string]string{"identity_mode": "tibuild-browser", "route_id": "tibuild-v2-browser"}, attrs.GetContextExtensions())
				input := attrs.GetRequest().GetHttp()
				require.Equal(t, "prow.tidb.net", input.GetHost())
				require.Equal(t, http.MethodPost, input.GetMethod())
				require.Equal(t, "/tibuild/api/v2/devbuilds", input.GetPath())
				require.Equal(t, map[string]string{"x-tibuild-id-token": "test-token"}, input.GetHeaders())
				return tc.response, tc.err
			}), "prow.tidb.net")

			// A capabilities GET must ask about the same POST capability as the Gateway.
			handler := identity.Middleware(identity.Credentials{
				BrowserOIDC: testBrowserCredential{},
			}, identity.HTTPOptions{
				BrowserTokenHeader: "X-Tibuild-Id-Token",
				BrowserMode:        func(*http.Request) identity.BrowserMode { return identity.BrowserAllowed },
			})(http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) {
				allowed, err := check(r.Context())
				require.Equal(t, tc.allowed, allowed)
				if tc.err != nil || tc.name == "missing status" {
					require.Error(t, err)
				} else {
					require.NoError(t, err)
				}
			}))
			r := httptest.NewRequest(http.MethodGet, "/api/v2/devbuilds/capabilities", nil)
			r.Header.Set("X-Tibuild-Id-Token", "test-token")
			handler.ServeHTTP(httptest.NewRecorder(), r)
		})
	}
}
