// Package management implements a GET-only, single-upstream pilot. It has no
// dependency on the credential service or access to the mutable ledger.
package management

import (
	"context"
	"crypto/rand"
	"encoding/json"
	"errors"
	"net/http"
	"strconv"
	"strings"
	"sync/atomic"
	"time"

	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/onboarding"
	"github.com/coreos/go-oidc/v3/oidc"
)

const Header = "X-Gsa-Id-Token"
const prefix = "/gsa-broker/api/v1/"
const issuer = "https://accounts.google.com"

type Snapshots = atomic.Pointer[onboarding.Snapshot]
type Verify func(context.Context, string) (string, error)

func Google(ctx context.Context, audience string) Verify {
	keys := oidc.NewRemoteKeySet(oidc.ClientContext(ctx, &http.Client{Timeout: 5 * time.Second}), "https://www.googleapis.com/oauth2/v3/certs")
	return verifier(keys, audience)
}
func verifier(keys oidc.KeySet, audience string) Verify {
	v := oidc.NewVerifier(issuer, keys, &oidc.Config{ClientID: audience})
	return func(ctx context.Context, raw string) (string, error) {
		token, err := v.Verify(ctx, raw)
		var claims struct {
			Email    string `json:"email"`
			Verified bool   `json:"email_verified"`
			Domain   string `json:"hd"`
		}
		if err != nil || token.Issuer != issuer || token.Subject == "" || len(token.Audience) != 1 || token.IssuedAt.IsZero() || token.IssuedAt.After(time.Now().Add(30*time.Second)) || token.Claims(&claims) != nil || !claims.Verified || claims.Domain != "pingcap.com" || !strings.HasSuffix(claims.Email, "@pingcap.com") {
			return "", errors.New("invalid identity")
		}
		return strings.ToLower(claims.Email), nil
	}
}

func Handler(s *Snapshots, pilot string, verify Verify) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("X-Content-Type-Options", "nosniff")
		requestID := rand.Text()
		w.Header().Set("X-Request-Id", requestID)
		send := func(data any) { _ = json.NewEncoder(w).Encode(data) }
		fail := func(code int) {
			w.WriteHeader(code)
			send(map[string]string{"code": strconv.Itoa(code), "message": http.StatusText(code), "requestId": requestID})
		}
		if r.Method != http.MethodGet {
			w.Header().Set("Allow", "GET")
			fail(405)
			return
		}
		tokens := r.Header.Values(Header)
		if len(tokens) != 1 || tokens[0] == "" || strings.Contains(tokens[0], ",") || len(r.Header.Values("Authorization")) != 0 {
			fail(401)
			return
		}
		email, err := verify(r.Context(), tokens[0])
		if err != nil || email == "" {
			fail(401)
			return
		}
		if email != pilot {
			fail(403)
			return
		}
		snap := s.Load()
		if snap == nil {
			fail(503)
			return
		}
		path, ok := strings.CutPrefix(r.URL.EscapedPath(), prefix)
		if !ok {
			fail(404)
			return
		}
		meta := map[string]any{"capturedAt": snap.CapturedAt, "incomplete": snap.Incomplete}
		switch path {
		case "me":
			send(map[string]string{"email": email})
			return
		case "policies":
			meta["policies"] = snap.Policies
			send(meta)
			return
		case "advisories":
			q := r.URL.Query()
			page, limit := 1, 25
			for key, values := range q {
				if len(values) != 1 {
					fail(400)
					return
				}
				n, e := strconv.Atoi(values[0])
				if e != nil || n < 1 || n > 1000000 {
					fail(400)
					return
				}
				switch key {
				case "page":
					page = n
				case "limit":
					if n > 50 {
						fail(400)
						return
					}
					limit = n
				default:
					fail(400)
					return
				}
			}
			total := len(snap.Items)
			start := min((page-1)*limit, total)
			meta["total"] = total
			meta["items"] = snap.Items[start:min(start+limit, total)]
			send(meta)
			return
		}
		for _, item := range snap.Items {
			if path == "advisories/"+item.ID {
				meta["item"] = item
				send(meta)
				return
			}
			if item.Operation != nil && path == "operations/"+item.Operation.ID {
				meta["operation"] = item.Operation
				send(meta)
				return
			}
		}
		fail(404)
	})
}
