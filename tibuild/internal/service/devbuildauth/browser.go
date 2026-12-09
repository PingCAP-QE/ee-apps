package devbuildauth

import (
	"context"
	"errors"
	"io"
	"net/http"
	"time"

	"github.com/PingCAP-QE/ee-apps/shared/go/identity"
	authv3 "github.com/envoyproxy/go-control-plane/envoy/service/auth/v3"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/credentials/insecure"
)

// BrowserCreateCheck authorizes the current browser session for DevBuild creation.
type BrowserCreateCheck func(context.Context) (bool, error)

type browserCreatePermissionKey struct{}

func WithBrowserCreatePermission(ctx context.Context) context.Context {
	return context.WithValue(ctx, browserCreatePermissionKey{}, true)
}

func BrowserCreatePermitted(ctx context.Context) bool {
	allowed, _ := ctx.Value(browserCreatePermissionKey{}).(bool)
	return allowed
}

// NewBrowserCreateCheck uses the same authzd route and capability as the public
// Gateway. The check also protects callers reaching TiBuild over ClusterIP.
func NewBrowserCreateCheck(address, host string) (BrowserCreateCheck, io.Closer, error) {
	if address == "" {
		return nil, nil, nil
	}
	if host == "" {
		return nil, nil, errors.New("browser create authorization host is required")
	}
	// Authzd exposes its internal gRPC listener on port 9002 inside the cluster.
	conn, err := grpc.NewClient(address, grpc.WithTransportCredentials(insecure.NewCredentials()))
	if err != nil {
		return nil, nil, err
	}
	return browserCreateCheck(authv3.NewAuthorizationClient(conn), host), conn, nil
}

func browserCreateCheck(client authv3.AuthorizationClient, host string) BrowserCreateCheck {
	return func(ctx context.Context) (bool, error) {
		token := identity.BrowserIDTokenFromContext(ctx)
		if token == "" {
			return false, nil
		}
		ctx, cancel := context.WithTimeout(ctx, 2*time.Second)
		defer cancel()

		response, err := client.Check(ctx, &authv3.CheckRequest{
			Attributes: &authv3.AttributeContext{
				ContextExtensions: map[string]string{
					"identity_mode": "tibuild-browser",
					"route_id":      "tibuild-v2-browser",
				},
				Request: &authv3.AttributeContext_Request{
					Http: &authv3.AttributeContext_HttpRequest{
						Method: http.MethodPost,
						Host:   host,
						Path:   "/tibuild/api/v2/devbuilds",
						Headers: map[string]string{
							"x-tibuild-id-token": token,
						},
					},
				},
			},
		})
		if err != nil {
			return false, err
		}
		if response.GetStatus() == nil {
			return false, errors.New("authzd returned no decision status")
		}
		switch codes.Code(response.GetStatus().GetCode()) {
		case codes.OK:
			return response.GetOkResponse() != nil, nil
		case codes.PermissionDenied:
			return false, nil
		default:
			return false, errors.New("authzd returned an unexpected decision")
		}
	}
}
