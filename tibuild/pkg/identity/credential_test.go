package identity

import (
	"context"
	"crypto/rand"
	"crypto/rsa"
	"encoding/base64"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"

	gojose "github.com/go-jose/go-jose/v4"
	"github.com/golang-jwt/jwt/v5"
	authv1 "k8s.io/api/authentication/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/client-go/kubernetes/fake"
	k8stesting "k8s.io/client-go/testing"
)

type stubSource struct {
	user User
	err  error
}

func (s stubSource) Verify(context.Context, string) (User, error) {
	return s.user, s.err
}

func requestWithToken(token string) *http.Request {
	request := httptest.NewRequest(http.MethodPost, "/tibuild/api/v2/devbuilds", nil)
	if token != "" {
		request.Header.Set("Authorization", "Bearer "+token)
	}
	return request
}

// principalThrough runs one request through the middleware and returns the
// principal it established, if any.
func principalThrough(handler http.Handler, token string) (User, bool) {
	var seen User
	var ok bool
	handler.ServeHTTP(httptest.NewRecorder(), requestWithToken(token))
	return seen, ok
}

func TestCredentialMiddlewareUsesServiceAccountSourceForUnknownIssuer(t *testing.T) {
	var seen User
	var hasPrincipal bool
	middleware := NewCredentialMiddleware(Headers{}, Policy{}, Credentials{
		ServiceAccount: stubSource{user: User{
			ID:      "system:serviceaccount:chatops-lark:chatops-lark",
			Email:   "serviceaccount:chatops-lark:chatops-lark",
			Service: true,
		}},
	})
	handler := middleware(http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) {
		seen, hasPrincipal = FromContext(r.Context())
	}))
	handler.ServeHTTP(httptest.NewRecorder(), requestWithToken("opaque"))

	if !hasPrincipal || seen.Email != "serviceaccount:chatops-lark:chatops-lark" || !seen.Service {
		t.Fatalf("principal = %+v (present=%v), want the service account", seen, hasPrincipal)
	}
}

func TestCredentialMiddlewareRoutesTheOIDCIssuerToTheOIDCSource(t *testing.T) {
	middleware := NewCredentialMiddleware(Headers{}, Policy{}, Credentials{
		OIDC:           stubSource{user: User{ID: "sub-1", Email: "alice@pingcap.com"}},
		OIDCIssuer:     "https://accounts.example.com",
		ServiceAccount: stubSource{user: User{ID: "wrong", Email: "wrong"}},
	})
	token := unsignedTokenWithIssuer(t, "https://accounts.example.com")

	var seen User
	handler := middleware(http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) {
		seen, _ = FromContext(r.Context())
	}))
	handler.ServeHTTP(httptest.NewRecorder(), requestWithToken(token))

	if seen.Email != "alice@pingcap.com" {
		t.Fatalf("principal = %+v, want the OIDC principal", seen)
	}
}

func TestCredentialMiddlewareLeavesNoPrincipalWhenVerificationFails(t *testing.T) {
	middleware := NewCredentialMiddleware(Headers{}, Policy{}, Credentials{
		ServiceAccount: stubSource{err: ErrNotAuthenticated},
	})
	hasPrincipal := true
	handler := middleware(http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) {
		_, hasPrincipal = FromContext(r.Context())
	}))
	handler.ServeHTTP(httptest.NewRecorder(), requestWithToken("forged"))

	if hasPrincipal {
		t.Fatal("a token that failed verification produced a principal")
	}
}

func TestBrowserCredentialAppliesOnlyToReadsWithoutBearer(t *testing.T) {
	cases := []struct {
		method, bearer, want string
	}{
		{http.MethodGet, "", "alice@pingcap.com"},
		{http.MethodGet, "machine-token", "serviceaccount:ee-cd:publisher"},
		{http.MethodPost, "", ""},
	}
	for _, tc := range cases {
		t.Run(tc.method+tc.bearer, func(t *testing.T) {
			middleware := NewCredentialMiddleware(Headers{}, Policy{}, Credentials{
				BrowserOIDC:    stubSource{user: User{Email: "alice@pingcap.com"}},
				ServiceAccount: stubSource{user: User{Email: "serviceaccount:ee-cd:publisher", Service: true}},
			})
			handler := middleware(http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) {
				if r.Header.Get(BrowserIDTokenHeader) != "" {
					t.Fatal("browser ID token remained on the request after identity resolution")
				}
				user, _ := FromContext(r.Context())
				if user.Email != tc.want {
					t.Fatalf("principal = %q, want %q", user.Email, tc.want)
				}
			}))
			request := requestWithToken(tc.bearer)
			request.Method = tc.method
			request.Header.Set(BrowserIDTokenHeader, "browser-token")
			handler.ServeHTTP(httptest.NewRecorder(), request)
		})
	}
}

func TestCredentialMiddlewareFallsBackToTheServiceIdentityWithoutToken(t *testing.T) {
	middleware := NewCredentialMiddleware(Headers{}, Policy{
		ServiceIdentity: "tibuild-v2@pingcap.com",
		ServiceName:     "tibuild-v2",
	}, Credentials{ServiceAccount: stubSource{err: ErrNotAuthenticated}})

	var seen User
	handler := middleware(http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) {
		seen, _ = FromContext(r.Context())
	}))
	handler.ServeHTTP(httptest.NewRecorder(), httptest.NewRequest(http.MethodGet, "/", nil))

	if seen.Email != "tibuild-v2@pingcap.com" || !seen.Service {
		t.Fatalf("principal = %+v, want the configured service identity", seen)
	}
}

func TestServiceAccountVerifierAcceptsOnlyServiceAccounts(t *testing.T) {
	for _, tc := range []struct {
		name          string
		authenticated bool
		username      string
		wantEmail     string
		wantErr       bool
	}{
		{
			name: "a pod token", authenticated: true,
			username:  "system:serviceaccount:chatops-lark:chatops-lark",
			wantEmail: "serviceaccount:chatops-lark:chatops-lark",
		},
		{name: "an unauthenticated token", authenticated: false, wantErr: true},
		{name: "a node identity", authenticated: true, username: "system:node:gke-node-1", wantErr: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			client := fake.NewSimpleClientset()
			client.PrependReactor("create", "tokenreviews", func(k8stesting.Action) (bool, runtime.Object, error) {
				return true, &authv1.TokenReview{
					Status: authv1.TokenReviewStatus{
						Authenticated: tc.authenticated,
						User:          authv1.UserInfo{Username: tc.username},
						Audiences:     []string{"tibuild-v2"},
					},
				}, nil
			})

			user, err := NewServiceAccountVerifier(client, []string{"tibuild-v2"}).Verify(context.Background(), "token")
			if tc.wantErr {
				if err == nil {
					t.Fatalf("got principal %+v, want an error", user)
				}
				return
			}
			if err != nil {
				t.Fatalf("verify: %v", err)
			}
			if user.Email != tc.wantEmail || !user.Service {
				t.Fatalf("principal = %+v, want %q", user, tc.wantEmail)
			}
		})
	}
}

func TestOIDCCredentialsShareIssuerKeysAndSeparatePolicies(t *testing.T) {
	key, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatal(err)
	}
	const keyID = "test-key"
	var discoveryRequests, keyRequests atomic.Int32

	var server *httptest.Server
	server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/.well-known/openid-configuration":
			discoveryRequests.Add(1)
			_ = json.NewEncoder(w).Encode(map[string]any{
				"issuer":                                server.URL,
				"jwks_uri":                              server.URL + "/keys",
				"id_token_signing_alg_values_supported": []string{"RS256"},
				"response_types_supported":              []string{"id_token"},
				"subject_types_supported":               []string{"public"},
			})
		case "/keys":
			keyRequests.Add(1)
			_ = json.NewEncoder(w).Encode(gojose.JSONWebKeySet{Keys: []gojose.JSONWebKey{{
				Key: &key.PublicKey, KeyID: keyID, Algorithm: "RS256", Use: "sig",
			}}})
		default:
			http.NotFound(w, r)
		}
	}))
	defer server.Close()

	token := jwt.NewWithClaims(jwt.SigningMethodRS256, jwt.MapClaims{
		"iss": server.URL, "aud": "tibuild-v2", "sub": "user-1",
		"email": "alice@pingcap.com", "exp": time.Now().Add(5 * time.Minute).Unix(),
	})
	token.Header["kid"] = keyID
	signed, err := token.SignedString(key)
	if err != nil {
		t.Fatal(err)
	}

	ctx := context.Background()
	credentials, err := NewOIDCCredentials(ctx, server.URL, []string{"tibuild-v2"}, "browser-client", server.Client())
	if err != nil {
		t.Fatalf("build credentials: %v", err)
	}
	user, err := credentials.OIDC.Verify(ctx, signed)
	if err != nil {
		t.Fatalf("verify: %v", err)
	}
	if user.Email != "alice@pingcap.com" || user.ID != "user-1" {
		t.Fatalf("principal = %+v", user)
	}

	claims := token.Claims.(jwt.MapClaims)
	claims["email_verified"] = true
	if machineToken, err := token.SignedString(key); err != nil {
		t.Fatal(err)
	} else if _, err := credentials.BrowserOIDC.Verify(ctx, machineToken); err == nil {
		t.Fatal("a token with the machine audience verified as a browser token")
	}
	claims["aud"] = "browser-client"
	claims["name"] = "Alice"
	for _, verified := range []bool{false, true} {
		claims["email_verified"] = verified
		browserToken, err := token.SignedString(key)
		if err != nil {
			t.Fatal(err)
		}
		if _, err := credentials.OIDC.Verify(ctx, browserToken); err == nil {
			t.Fatal("a browser token verified as a machine token")
		}
		user, err := credentials.BrowserOIDC.Verify(ctx, browserToken)
		if !verified && err == nil {
			t.Fatal("an unverified email authenticated")
		}
		if verified && (err != nil || user.Name != "Alice" || user.Email != "alice@pingcap.com") {
			t.Fatalf("browser profile = %+v, err = %v", user, err)
		}
	}

	if discovery, keys := discoveryRequests.Load(), keyRequests.Load(); discovery != 1 || keys != 1 {
		t.Fatalf("issuer requests: %d discovery, %d JWKS; want one of each", discovery, keys)
	}
	if _, err := credentials.OIDC.Verify(ctx, signed+"x"); err == nil {
		t.Fatal("a tampered token verified")
	}

	machineOnly, err := NewOIDCCredentials(ctx, server.URL, []string{"tibuild-v2"}, "", server.Client())
	if err != nil || machineOnly.BrowserOIDC != nil || machineOnly.OIDC == nil {
		t.Fatalf("machine only credentials did not start: %v", err)
	}
	if _, err := machineOnly.OIDC.Verify(ctx, signed); err != nil {
		t.Fatalf("machine token without browser OIDC: %v", err)
	}
	if _, err := NewOIDCCredentials(ctx, server.URL, []string{"tibuild-v2"}, "tibuild-v2", server.Client()); err == nil {
		t.Fatal("overlapping machine and browser audiences accepted")
	}
}

// unsignedTokenWithIssuer builds a JWT whose middle segment names an issuer. The
// middleware reads that claim only to choose a verifier, so the signature is
// irrelevant here.
func unsignedTokenWithIssuer(t *testing.T, issuer string) string {
	t.Helper()
	payload, err := json.Marshal(map[string]string{"iss": issuer})
	if err != nil {
		t.Fatal(err)
	}
	return "header." + base64.RawURLEncoding.EncodeToString(payload) + ".signature"
}

// TestServiceAccountVerifierAcceptsAnyConfiguredAudience pins the migration
// shape: a configured list may contain both a purpose-bound audience and the
// apiserver's own audience, and a token for either one authenticates. Without
// this, moving callers to a new audience forces them to change in lockstep with
// the verifier or break.
func TestServiceAccountVerifierAcceptsAnyConfiguredAudience(t *testing.T) {
	const apiserverAudience = "https://kubernetes.default.svc"
	for _, tc := range []struct {
		name          string
		tokenAudience string
		configured    []string
		wantErr       bool
	}{
		{
			name:          "a purpose-bound token while the apiserver audience is also allowed",
			tokenAudience: "tibuild",
			configured:    []string{"tibuild", apiserverAudience},
		},
		{
			name:          "a default token while the apiserver audience is also allowed",
			tokenAudience: apiserverAudience,
			configured:    []string{"tibuild", apiserverAudience},
		},
		{
			name:          "a token for an audience that is not configured",
			tokenAudience: "something-else",
			configured:    []string{"tibuild"},
			wantErr:       true,
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			client := fake.NewSimpleClientset()
			client.PrependReactor("create", "tokenreviews", func(k8stesting.Action) (bool, runtime.Object, error) {
				return true, &authv1.TokenReview{
					Status: authv1.TokenReviewStatus{
						Authenticated: true,
						User:          authv1.UserInfo{Username: "system:serviceaccount:ee-cd:tibuild-publisher"},
						Audiences:     []string{tc.tokenAudience},
					},
				}, nil
			})

			user, err := NewServiceAccountVerifier(client, tc.configured).Verify(context.Background(), "token")
			if tc.wantErr {
				if err == nil {
					t.Fatalf("got principal %+v, want an error", user)
				}
				return
			}
			if err != nil {
				t.Fatalf("verify: %v", err)
			}
			if user.Email != "serviceaccount:ee-cd:tibuild-publisher" {
				t.Fatalf("principal = %+v", user)
			}
		})
	}
}

func TestBrowserCreateRequiresVerifiedBrowserIdentity(t *testing.T) {
	for _, tc := range []struct {
		name, token, bearer string
		source              CredentialSource
		wantStatus          int
	}{
		{name: "verified", token: "valid", source: stubSource{user: User{Email: "alice@pingcap.com"}}, wantStatus: http.StatusNoContent},
		{name: "missing", source: stubSource{user: User{Email: "alice@pingcap.com"}}, wantStatus: http.StatusUnauthorized},
		{name: "invalid", token: "invalid", source: stubSource{err: ErrNotAuthenticated}, wantStatus: http.StatusUnauthorized},
		{name: "no verifier", token: "valid", wantStatus: http.StatusUnauthorized},
		{name: "mixed credentials", token: "valid", bearer: "Bearer machine", source: stubSource{user: User{Email: "alice@pingcap.com"}}, wantStatus: http.StatusUnauthorized},
	} {
		t.Run(tc.name, func(t *testing.T) {
			handler := NewCredentialMiddleware(Headers{}, Policy{
				TrustHeaders: true, ServiceIdentity: "service@pingcap.com",
			}, Credentials{
				BrowserOIDC: tc.source, ServiceAccount: stubSource{user: User{Service: true}},
			})(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				user, ok := FromContext(r.Context())
				if !ok || !user.Browser || user.Email != "alice@pingcap.com" {
					t.Fatalf("principal = %+v (present=%v), want verified browser user", user, ok)
				}
				if r.Header.Get(BrowserIDTokenHeader) != "" {
					t.Fatal("forwarded browser ID token remained on request")
				}
				if BrowserIDTokenFromContext(r.Context()) != tc.token {
					t.Fatal("verified browser token was not available for authzd")
				}
				w.WriteHeader(http.StatusNoContent)
			}))
			r := httptest.NewRequest(http.MethodPost, "/api/v2/devbuilds", nil)
			r.Header.Set(BrowserClientHeader, "web")
			r.Header.Set(BrowserIDTokenHeader, tc.token)
			r.Header.Set("Authorization", tc.bearer)
			r.Header.Set("X-User-Email", "impersonated@pingcap.com")
			w := httptest.NewRecorder()
			handler.ServeHTTP(w, r)
			if w.Code != tc.wantStatus {
				t.Fatalf("status = %d, want %d", w.Code, tc.wantStatus)
			}
		})
	}
}
