package httpmiddleware

import (
	"encoding/json"
	"net/http"

	"github.com/PingCAP-QE/ee-apps/shared/go/identity"
	devbuildsvr "github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/http/devbuild/server"
	goahttp "goa.design/goa/v3/http"
)

const browserClientHeader = "X-Tibuild-Client"

func isMarkedBrowserCreate(r *http.Request) bool {
	return r.Pattern == devbuildCreatePattern && r.Header.Get(browserClientHeader) == "web"
}

// RejectBrowserCreate keeps browser writes off the API listener used by direct callers.
func RejectBrowserCreate(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Pattern == devbuildCreatePattern &&
			(r.Header.Get(browserClientHeader) == "web" || r.Header.Get(browserIDTokenHeader) != "") {
			writeAuthorizationError(w, http.StatusForbidden, "Browser creation requires the Gateway.")
			return
		}
		next.ServeHTTP(w, r)
	})
}

// BrowserCreateMux serves the create operation on the listener restricted to
// the Gateway by network policy. Gateway/authzd authorizes the request, and
// TiBuild verifies the browser identity used to record the creator.
func BrowserCreateMux(logRequest, callerIdentity func(http.Handler) http.Handler, create http.Handler) http.Handler {
	mux := goahttp.NewMuxer()
	mux.Use(logRequest)
	mux.Use(callerIdentity)
	devbuildsvr.MountCreateHandler(mux, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		user, ok := identity.FromContext(r.Context())
		if !isMarkedBrowserCreate(r) || !ok || !user.Browser {
			writeAuthorizationError(w, http.StatusUnauthorized, "Sign in to create a development build.")
			return
		}
		create.ServeHTTP(w, r)
	}))
	return mux
}

func writeAuthorizationError(w http.ResponseWriter, status int, message string) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(struct {
		Code    int    `json:"code"`
		Message string `json:"message"`
	}{Code: status, Message: message})
}
