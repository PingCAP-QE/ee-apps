// Package gsadelegate relays an authenticated repository request to GSA broker.
// It owns no GitHub credential and has no credential cache.
package gsadelegate

import (
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"os"
	"strings"
	"time"

	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/config"
)

var ErrDenied = errors.New("gsa credential request denied")
var ErrUnavailable = errors.New("gsa credential service unavailable")

type Delegator interface {
	Exchange(context.Context, config.GSA, string, string, string) (string, error)
}

type Client struct{}

// Exchange uses the broker's own Kubernetes identity for service authentication,
// and forwards the original caller's proof for independent TokenReview by GSA.
func (Client) Exchange(ctx context.Context, cfg config.GSA, relayTokenFile, callerToken, repo string) (string, error) {
	if cfg.URL == "" || callerToken == "" {
		return "", ErrDenied
	}
	relay, err := os.ReadFile(relayTokenFile)
	if err != nil || strings.TrimSpace(string(relay)) == "" {
		return "", ErrUnavailable
	}
	transport := http.DefaultTransport.(*http.Transport).Clone()
	defer transport.CloseIdleConnections()
	transport.TLSClientConfig = &tls.Config{MinVersion: tls.VersionTLS12}
	if cfg.CAFile != "" {
		data, err := os.ReadFile(cfg.CAFile)
		roots, rootsErr := x509.SystemCertPool()
		if rootsErr != nil {
			roots = x509.NewCertPool()
		}
		if err != nil || !roots.AppendCertsFromPEM(data) {
			return "", ErrUnavailable
		}
		transport.TLSClientConfig.RootCAs = roots
	}
	client := &http.Client{Transport: transport, Timeout: 30 * time.Second,
		CheckRedirect: func(*http.Request, []*http.Request) error { return ErrUnavailable }}
	body, _ := json.Marshal(struct {
		Repo string `json:"repo"`
	}{repo})
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, strings.TrimRight(cfg.URL, "/")+"/v1/source-credential", bytes.NewReader(body))
	if err != nil {
		return "", ErrUnavailable
	}
	req.Header.Set("Authorization", "Bearer "+strings.TrimSpace(string(relay)))
	req.Header.Set("X-GSA-Caller-Token", callerToken)
	req.Header.Set("Content-Type", "application/json")
	resp, err := client.Do(req)
	if err != nil {
		return "", ErrUnavailable
	}
	defer resp.Body.Close()
	if resp.StatusCode == http.StatusUnauthorized || resp.StatusCode == http.StatusForbidden || resp.StatusCode == http.StatusNotFound {
		return "", ErrDenied
	}
	if resp.StatusCode != http.StatusOK {
		return "", ErrUnavailable
	}
	data, err := io.ReadAll(io.LimitReader(resp.Body, 16385))
	if err != nil || len(data) > 16384 {
		return "", ErrUnavailable
	}
	var result struct {
		Token  string `json:"token"`
		Source string `json:"source"`
	}
	if json.Unmarshal(data, &result) != nil || result.Source != "gsa" || result.Token == "" || strings.ContainsAny(result.Token, " \t\r\n") {
		return "", ErrUnavailable
	}
	return result.Token, nil
}
