package credentials

import (
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"os"
	"strings"
	"time"
)

type KubernetesReviewer struct {
	URL, TokenFile string
	Client         *http.Client
}

func NewKubernetesReviewer() (*KubernetesReviewer, error) {
	base := "/var/run/secrets/kubernetes.io/serviceaccount/"
	data, err := os.ReadFile(base + "ca.crt")
	roots := x509.NewCertPool()
	if err != nil || !roots.AppendCertsFromPEM(data) || os.Getenv("KUBERNETES_SERVICE_HOST") == "" || os.Getenv("KUBERNETES_SERVICE_PORT") == "" {
		return nil, errors.New("tokenreview_unavailable")
	}
	return &KubernetesReviewer{URL: "https://" + net.JoinHostPort(os.Getenv("KUBERNETES_SERVICE_HOST"), os.Getenv("KUBERNETES_SERVICE_PORT")), TokenFile: base + "token", Client: &http.Client{
		Timeout:       5 * time.Second,
		Transport:     &http.Transport{TLSClientConfig: &tls.Config{MinVersion: tls.VersionTLS12, RootCAs: roots}},
		CheckRedirect: func(*http.Request, []*http.Request) error { return errors.New("redirect_rejected") },
	}}, nil
}

func (k *KubernetesReviewer) Review(ctx context.Context, token string) (Identity, error) {
	subject, err := k.ReviewSubject(ctx, token)
	if err != nil {
		return Identity{}, err
	}
	parts := strings.Split(subject, ":")
	if len(parts) != 4 || parts[0] != "system" || parts[1] != "serviceaccount" || parts[2] == "" || parts[3] == "" {
		return Identity{}, errors.New("identity_not_verified")
	}
	return Identity{parts[2], parts[3]}, nil
}

// ReviewSubject authenticates a management principal. Source-credential callers
// continue to use Review, which accepts only Kubernetes ServiceAccounts.
func (k *KubernetesReviewer) ReviewSubject(ctx context.Context, token string) (string, error) {
	fail := errors.New("identity_not_verified")
	if token == "" || strings.ContainsAny(token, " \t\r\n") {
		return "", fail
	}
	reviewer, err := os.ReadFile(k.TokenFile)
	if err != nil || strings.TrimSpace(string(reviewer)) == "" {
		return "", ErrUnavailable
	}
	data, _ := json.Marshal(map[string]any{"apiVersion": "authentication.k8s.io/v1", "kind": "TokenReview", "spec": map[string]string{"token": token}})
	r, err := http.NewRequestWithContext(ctx, http.MethodPost, k.URL+"/apis/authentication.k8s.io/v1/tokenreviews", bytes.NewReader(data))
	if err != nil {
		return "", ErrUnavailable
	}
	r.Header.Set("Authorization", "Bearer "+strings.TrimSpace(string(reviewer)))
	r.Header.Set("Content-Type", "application/json")
	resp, err := k.Client.Do(r)
	if err != nil {
		return "", ErrUnavailable
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusCreated && resp.StatusCode != http.StatusOK {
		return "", ErrUnavailable
	}
	var result struct {
		Status struct {
			Authenticated bool   `json:"authenticated"`
			Error         string `json:"error"`
			User          struct {
				Username string `json:"username"`
			} `json:"user"`
		} `json:"status"`
	}
	if json.NewDecoder(io.LimitReader(resp.Body, 16384)).Decode(&result) != nil || result.Status.Error != "" {
		return "", ErrUnavailable
	}
	if !result.Status.Authenticated {
		return "", fail
	}
	subject := result.Status.User.Username
	if subject == "" || len(subject) > 512 || strings.ContainsAny(subject, " \r\n\t") || subject == "system:anonymous" {
		return "", fail
	}
	return subject, nil
}
