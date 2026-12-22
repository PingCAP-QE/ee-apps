package management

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
	"sort"
	"time"
)

// The diagnostic workload has no service-account token or issuer credentials.
// Resolve only the chart's headless Service, verify the broker DNS SAN, and
// use a dedicated read-only proof. Never proxy cookies, user tokens or URLs.
type cluster struct {
	client   *http.Client
	proof    string
	expected int
	discover func(context.Context) ([]string, error)
}

func Cluster(proof string, expected int, caFile string) (http.Handler, error) {
	roots := x509.NewCertPool()
	pem, err := os.ReadFile(caFile)
	if err != nil || !roots.AppendCertsFromPEM(pem) || proof == "" || expected < 1 {
		return nil, errors.New("invalid diagnostic configuration")
	}
	client := &http.Client{Timeout: 4 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
		Transport: &http.Transport{TLSClientConfig: &tls.Config{RootCAs: roots, ServerName: "github-token-broker.github-token-broker.svc", MinVersion: tls.VersionTLS12}, IdleConnTimeout: 30 * time.Second}}
	return &cluster{client: client, proof: proof, expected: expected, discover: func(ctx context.Context) ([]string, error) {
		ips, e := net.DefaultResolver.LookupIPAddr(ctx, "github-token-broker-readers.github-token-broker.svc.cluster.local.")
		if e != nil || len(ips) > 32 {
			return nil, errors.New("reader discovery failed")
		}
		var hosts []string
		for _, a := range ips {
			hosts = append(hosts, "https://"+net.JoinHostPort(a.IP.String(), "9443"))
		}
		sort.Strings(hosts)
		return hosts, nil
	}}, nil
}

func coverage(reports []Report, expected, discovered int, now time.Time) string {
	if expected < 1 || expected != discovered || len(reports) != expected {
		return "partial"
	}
	seen := map[string]bool{}
	for _, r := range reports {
		if r.Instance == "" || seen[r.Instance] {
			return "partial"
		}
		seen[r.Instance] = true
		age := now.Sub(r.ObservedAt)
		if age > 30*time.Second || age < -5*time.Second {
			return "stale"
		}
		if r.Failure != "" || r.Target == "" {
			return "failed"
		}
		if r.Target != reports[0].Target || r.Digest != r.Target {
			return "different"
		}
	}
	// Count plus DNS is an observation, never proof of global convergence.
	return "consistent"
}

func (c *cluster) fetch(ctx context.Context, method, address string, body []byte) ([]byte, int) {
	req, err := http.NewRequestWithContext(ctx, method, address, bytes.NewReader(body))
	if err != nil {
		return nil, 503
	}
	req.Header.Set("Authorization", "Bearer "+c.proof)
	resp, err := c.client.Do(req)
	if err != nil {
		return nil, 503
	}
	defer resp.Body.Close()
	if resp.StatusCode == 400 || resp.StatusCode == 409 {
		return nil, resp.StatusCode
	}
	if resp.StatusCode != 200 || resp.Header.Get("Content-Type") != "application/json" {
		return nil, 503
	}
	data, err := io.ReadAll(io.LimitReader(resp.Body, 2<<20))
	if err != nil || !json.Valid(data) {
		return nil, 503
	}
	return data, 200
}

func (c *cluster) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	ctx, cancel := context.WithTimeout(r.Context(), 6*time.Second)
	defer cancel()
	hosts, err := c.discover(ctx)
	if r.URL.Path == "/status" {
		results := make(chan Report, len(hosts))
		for _, host := range hosts {
			go func() {
				data, _ := c.fetch(ctx, "GET", host+"/status", nil)
				var p Report
				if json.Unmarshal(data, &p) != nil {
					p = Report{}
				}
				results <- p
			}()
		}
		reports := []Report{}
		for range hosts {
			if p := <-results; p.Instance != "" {
				reports = append(reports, p)
			}
		}
		sort.Slice(reports, func(i, j int) bool { return reports[i].Instance < reports[j].Instance })
		now := time.Now().UTC()
		_ = json.NewEncoder(w).Encode(map[string]any{"cluster": "gcp", "observedAt": now, "expected": c.expected, "discovered": len(hosts), "reports": reports, "coverage": coverage(reports, c.expected, len(hosts), now)})
		return
	}
	if err != nil || len(hosts) == 0 {
		fail(w, 503)
		return
	}
	var body []byte
	target := hosts[0]
	switch r.URL.Path {
	case "/policies":
		target += "/policies?" + r.URL.RawQuery
	case "/simulations":
		target += "/simulations"
		body, err = io.ReadAll(http.MaxBytesReader(w, r.Body, 16384))
		if err != nil {
			fail(w, 413)
			return
		}
	default:
		fail(w, 404)
		return
	}
	data, code := c.fetch(ctx, r.Method, target, body)
	if code != 200 {
		fail(w, code)
		return
	}
	_, _ = w.Write(data)
}
