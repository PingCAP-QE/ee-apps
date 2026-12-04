package identity

import (
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"strings"
	"time"
)

// ErrNotAuthenticated means the API server did not authenticate the token.
var ErrNotAuthenticated = errors.New("token did not authenticate")

// KubernetesConfig configures ServiceAccount token verification.
type KubernetesConfig struct {
	// APIURL is the in-cluster API server, for example
	// https://kubernetes.default.svc.
	APIURL string
	// TokenFile is the pod's own token, used to authenticate the TokenReview.
	TokenFile string
	// CAFile is the cluster CA that signed the API server's certificate.
	CAFile string
	// PrincipalPrefix is prepended to "<namespace>/<name>", for example
	// "workload:kubernetes/".
	PrincipalPrefix string
	// Timeout bounds one TokenReview. Zero means two seconds, matching the
	// ext_authz timeout.
	Timeout time.Duration
}

// KubernetesVerifier authenticates a token with the Kubernetes TokenReview API.
//
// The API server is the only authority on whether a token is a valid ServiceAccount
// token for this cluster, so the verifier asks it instead of parsing claims. It is
// used for callers that present a ServiceAccount token rather than a JWT - the
// GitHub token broker's CI clients are the first.
type KubernetesVerifier struct {
	config KubernetesConfig
	client *http.Client
}

// NewKubernetesVerifier loads the cluster CA and prepares the client.
func NewKubernetesVerifier(cfg KubernetesConfig) (*KubernetesVerifier, error) {
	if cfg.APIURL == "" || cfg.TokenFile == "" || cfg.PrincipalPrefix == "" {
		return nil, errors.New("api url, token file, and principal prefix are required")
	}
	// The canonical subject is a workload, like the Google machine callers:
	// workload:kubernetes/<namespace>/<name>. OpenFGA's caller relation accepts
	// user, workload and team members, not an ad-hoc serviceaccount type.
	if !strings.HasPrefix(cfg.PrincipalPrefix, "workload:") {
		return nil, errors.New("principal prefix must start with workload:")
	}
	caPEM, err := os.ReadFile(cfg.CAFile)
	if err != nil {
		return nil, fmt.Errorf("read cluster CA: %w", err)
	}
	pool := x509.NewCertPool()
	if !pool.AppendCertsFromPEM(caPEM) {
		return nil, errors.New("cluster CA contains no certificate")
	}
	timeout := cfg.Timeout
	if timeout <= 0 {
		timeout = 2 * time.Second
	}
	return &KubernetesVerifier{
		config: cfg,
		client: &http.Client{
			Timeout: timeout,
			Transport: &http.Transport{
				TLSClientConfig: &tls.Config{RootCAs: pool, MinVersion: tls.VersionTLS12},
			},
		},
	}, nil
}

// Verify authenticates raw and returns the ServiceAccount principal.
func (v *KubernetesVerifier) Verify(ctx context.Context, raw string) (Principal, error) {
	ownToken, err := os.ReadFile(v.config.TokenFile)
	if err != nil {
		return Principal{}, fmt.Errorf("read own service account token: %w", err)
	}
	body, err := json.Marshal(map[string]any{
		"apiVersion": "authentication.k8s.io/v1",
		"kind":       "TokenReview",
		"spec":       map[string]any{"token": raw},
	})
	if err != nil {
		return Principal{}, fmt.Errorf("encode token review: %w", err)
	}
	url := strings.TrimRight(v.config.APIURL, "/") + "/apis/authentication.k8s.io/v1/tokenreviews"
	request, err := http.NewRequestWithContext(ctx, http.MethodPost, url, bytes.NewReader(body))
	if err != nil {
		return Principal{}, fmt.Errorf("build token review: %w", err)
	}
	request.Header.Set("Authorization", "Bearer "+strings.TrimSpace(string(ownToken)))
	request.Header.Set("Content-Type", "application/json")

	response, err := v.client.Do(request)
	if err != nil {
		return Principal{}, fmt.Errorf("token review: %w", err)
	}
	defer response.Body.Close()
	if response.StatusCode != http.StatusCreated && response.StatusCode != http.StatusOK {
		return Principal{}, fmt.Errorf("token review answered %s", response.Status)
	}
	var review struct {
		Status struct {
			Authenticated bool   `json:"authenticated"`
			Error         string `json:"error"`
			User          struct {
				Username string `json:"username"`
			} `json:"user"`
		} `json:"status"`
	}
	if err := json.NewDecoder(io.LimitReader(response.Body, 1<<20)).Decode(&review); err != nil {
		return Principal{}, fmt.Errorf("decode token review: %w", err)
	}
	if !review.Status.Authenticated {
		return Principal{}, ErrNotAuthenticated
	}
	namespace, name, ok := parseServiceAccount(review.Status.User.Username)
	if !ok {
		return Principal{}, fmt.Errorf("%w: %q is not a service account", ErrNotAuthenticated, review.Status.User.Username)
	}
	return Principal{Subject: v.config.PrincipalPrefix + namespace + "/" + name}, nil
}

// parseServiceAccount accepts exactly "system:serviceaccount:<namespace>:<name>".
// A node or user identity must not inherit a pod's capability.
func parseServiceAccount(username string) (string, string, bool) {
	const prefix = "system:serviceaccount:"
	if !strings.HasPrefix(username, prefix) {
		return "", "", false
	}
	rest := strings.TrimPrefix(username, prefix)
	namespace, name, ok := strings.Cut(rest, ":")
	if !ok || namespace == "" || name == "" || strings.Contains(name, ":") {
		return "", "", false
	}
	return namespace, name, true
}
