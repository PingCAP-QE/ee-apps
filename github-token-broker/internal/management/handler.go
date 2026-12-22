package management

import (
	"context"
	"crypto/rand"
	"encoding/json"
	"errors"
	"mime"
	"net/http"
	"strconv"
	"strings"
	"time"

	"github.com/coreos/go-oidc/v3/oidc"
)

const Header = "X-Authzd-Id-Token"
const prefix = "/github-broker/api/v1/"
const origin = "https://prow.pingcap.net"
const issuer = "https://accounts.google.com"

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

func fail(w http.ResponseWriter, status int) {
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(map[string]string{"code": strconv.Itoa(status), "message": http.StatusText(status), "requestId": w.Header().Get("X-Request-Id")})
}

// Gateway revalidates identity. Only the isolated Envoy route enforcing
// authzd/OpenFGA read or invoke may reach this listener.
func Gateway(verify Verify, next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("X-Content-Type-Options", "nosniff")
		w.Header().Set("X-Request-Id", rand.Text())
		values := r.Header.Values(Header)
		if len(values) != 1 || values[0] == "" || strings.ContainsAny(values[0], ", \t") || len(r.Header.Values("Authorization")) != 0 || len(r.Header.Values("Cookie")) != 0 {
			fail(w, 401)
			return
		}
		email, err := verify(r.Context(), values[0])
		if err != nil || email == "" {
			fail(w, 401)
			return
		}
		path, ok := strings.CutPrefix(r.URL.EscapedPath(), prefix)
		if !ok {
			fail(w, 404)
			return
		}
		switch path {
		case "me", "policies", "status":
			if r.Method != "GET" {
				fail(w, 405)
				return
			}
			if path == "me" {
				_ = json.NewEncoder(w).Encode(map[string]string{"email": email})
				return
			}
		case "simulations":
			if r.Method != "POST" {
				fail(w, 405)
				return
			}
			if len(r.Header.Values("Origin")) != 1 || r.Header.Get("Origin") != origin {
				fail(w, 403)
				return
			}
			if media, _, e := mime.ParseMediaType(r.Header.Get("Content-Type")); e != nil || media != "application/json" {
				fail(w, 415)
				return
			}
		default:
			fail(w, 404)
			return
		}
		clean := r.Clone(r.Context())
		clean.Header = make(http.Header)
		clean.URL.Path = "/" + path
		clean.URL.RawPath = ""
		next.ServeHTTP(w, clean)
	})
}
