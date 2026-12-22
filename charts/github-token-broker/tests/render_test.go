package chart_test

import (
	"errors"
	"io"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"testing"

	"gopkg.in/yaml.v3"
)

// Run from the Go module: go test ../charts/github-token-broker/tests/render_test.go
func render(t *testing.T, settings ...string) ([]map[string]any, error) {
	t.Helper()
	args := make([]string, 0, 2*len(settings))
	for _, setting := range settings {
		args = append(args, "--set", setting)
	}
	return renderArgs(t, args...)
}

func renderArgs(t *testing.T, flags ...string) ([]map[string]any, error) {
	t.Helper()
	_, source, _, _ := runtime.Caller(0)
	chart := filepath.Dir(filepath.Dir(source))
	args := []string{"template", "broker", chart, "--namespace", "ci"}
	args = append(args, flags...)
	output, err := exec.Command("helm", args...).CombinedOutput()
	if err != nil {
		return nil, errors.New(string(output))
	}
	decoder := yaml.NewDecoder(strings.NewReader(string(output)))
	var objects []map[string]any
	for {
		var object map[string]any
		if err := decoder.Decode(&object); err != nil {
			if err == io.EOF {
				break
			}
			t.Fatal(err)
		}
		if object != nil {
			objects = append(objects, object)
		}
	}
	return objects, nil
}

func object(t *testing.T, objects []map[string]any, kind string) map[string]any {
	t.Helper()
	for _, item := range objects {
		if item["kind"] == kind {
			return item
		}
	}
	t.Fatalf("missing %s", kind)
	return nil
}

func mapping(value any, keys ...string) map[string]any {
	for _, key := range keys {
		value = value.(map[string]any)[key]
	}
	return value.(map[string]any)
}

func TestRenderHTTPAndTLS(t *testing.T) {
	for _, enabled := range []bool{false, true} {
		name := "HTTP default"
		settings := []string{"networkPolicy.ingressNamespaces={ci}"}
		if enabled {
			name = "TLS custom keys and ports"
			settings = append(settings, "cache.minRemaining=1h", "server.tls.enabled=true", "server.tls.existingSecret=broker-tls", "server.tls.certKey=certificate", "server.tls.keyKey=privateKey", "server.tls.port=9443", "service.httpsPort=444", "networkPolicy.tlsIngressNamespaces={arc-runners}", "serviceMonitor.enabled=true")
		}
		t.Run(name, func(t *testing.T) {
			objects, err := render(t, settings...)
			if err != nil {
				t.Fatal(err)
			}
			var cfg map[string]any
			if err := yaml.Unmarshal([]byte(mapping(object(t, objects, "ConfigMap"), "data")["config.yaml"].(string)), &cfg); err != nil {
				t.Fatal(err)
			}
			server := mapping(cfg, "server")
			if server["address"] != ":8080" {
				t.Fatalf("HTTP address changed: %v", server)
			}
			// Callers share a cache entry, so the lifetime floor must reach the
			// config the broker actually reads.
			wantRemaining := "15m"
			if enabled {
				wantRemaining = "1h"
			}
			if got := mapping(cfg, "cache")["min_remaining"]; got != wantRemaining {
				t.Fatalf("bad cache.min_remaining: %v", got)
			}
			spec := mapping(object(t, objects, "Deployment"), "spec", "template", "spec")
			container := spec["containers"].([]any)[0].(map[string]any)
			for _, probe := range []string{"livenessProbe", "readinessProbe"} {
				if mapping(container, probe, "httpGet")["port"] != "http" {
					t.Fatalf("%s changed", probe)
				}
			}
			service := mapping(object(t, objects, "Service"), "spec")
			servicePorts := service["ports"].([]any)
			if mapping(servicePorts[0])["name"] != "http" || mapping(servicePorts[0])["port"] != 80 {
				t.Fatal("HTTP service changed")
			}
			containerPorts := container["ports"].([]any)
			policyIngress := mapping(object(t, objects, "NetworkPolicy"), "spec")["ingress"].([]any)
			var tlsVolume, tlsMount map[string]any
			for _, volume := range spec["volumes"].([]any) {
				if mapping(volume)["name"] == "tls" {
					tlsVolume = mapping(volume)
				}
			}
			for _, mount := range container["volumeMounts"].([]any) {
				if mapping(mount)["name"] == "tls" {
					tlsMount = mapping(mount)
				}
			}
			if !enabled {
				if server["tls"] != nil || tlsVolume != nil || tlsMount != nil || len(servicePorts) != 1 || len(containerPorts) != 1 || len(policyIngress) != 1 || len(mapping(policyIngress[0])["ports"].([]any)) != 1 {
					t.Fatal("default render unexpectedly enables TLS")
				}
				return
			}
			tls := mapping(server, "tls")
			if tls["enabled"] != true || tls["address"] != ":9443" || tls["cert_file"] != "/etc/github-token-broker/tls/tls.crt" || tls["key_file"] != "/etc/github-token-broker/tls/tls.key" {
				t.Fatalf("bad TLS config: %v", tls)
			}
			if len(servicePorts) != 2 || mapping(servicePorts[1])["name"] != "https" || mapping(servicePorts[1])["targetPort"] != "https" || mapping(servicePorts[1])["port"] != 444 {
				t.Fatalf("bad service ports: %v", servicePorts)
			}
			if len(containerPorts) != 2 || mapping(containerPorts[1])["name"] != "https" || mapping(containerPorts[1])["containerPort"] != 9443 {
				t.Fatal("TLS container port mismatch")
			}
			// The plaintext consumers keep port 8080 only; the TLS port is
			// granted in its own rule, to its own namespace list.
			if len(policyIngress) != 2 {
				t.Fatalf("expected separate HTTP and TLS rules: %v", policyIngress)
			}
			if httpPorts := mapping(policyIngress[0])["ports"].([]any); len(httpPorts) != 1 || mapping(httpPorts[0])["port"] != 8080 {
				t.Fatalf("HTTP rule must stay 8080-only: %v", httpPorts)
			}
			tlsFrom := mapping(policyIngress[1])["from"].([]any)
			tlsPorts := mapping(policyIngress[1])["ports"].([]any)
			if len(tlsPorts) != 1 || mapping(tlsPorts[0])["port"] != 9443 {
				t.Fatalf("TLS rule must carry only the TLS port: %v", tlsPorts)
			}
			for _, source := range tlsFrom {
				if mapping(mapping(source), "namespaceSelector", "matchLabels")["kubernetes.io/metadata.name"] != "arc-runners" {
					t.Fatalf("TLS rule admits an unexpected namespace: %v", source)
				}
			}
			if tlsMount == nil || tlsMount["mountPath"] != "/etc/github-token-broker/tls" || tlsMount["readOnly"] != true || tlsMount["subPath"] != nil {
				t.Fatalf("bad TLS directory mount: %v", tlsMount)
			}
			secret := mapping(tlsVolume, "secret")
			items := secret["items"].([]any)
			if secret["secretName"] != "broker-tls" || len(items) != 2 || mapping(items[0])["key"] != "certificate" || mapping(items[0])["path"] != "tls.crt" || mapping(items[1])["key"] != "privateKey" || mapping(items[1])["path"] != "tls.key" {
				t.Fatalf("bad TLS Secret projection: %v", secret)
			}
			endpoint := mapping(object(t, objects, "ServiceMonitor"), "spec")["endpoints"].([]any)[0]
			if mapping(endpoint)["port"] != "http" {
				t.Fatal("ServiceMonitor changed")
			}
		})
	}
}

func TestNetworkPolicyScopesTLSPortSeparately(t *testing.T) {
	// A fresh install must not admit anyone: both lists default to empty.
	objects, err := render(t)
	if err != nil {
		t.Fatal(err)
	}
	if ingress := mapping(object(t, objects, "NetworkPolicy"), "spec")["ingress"]; ingress != nil {
		t.Fatalf("default install admits ingress: %v", ingress)
	}

	// A plaintext consumer must not gain the TLS port just because the listener
	// exists, and an empty TLS list must not fall back to "any namespace".
	objects, err = render(t, "networkPolicy.ingressNamespaces={ci}", "server.tls.enabled=true", "server.tls.existingSecret=broker-tls")
	if err != nil {
		t.Fatal(err)
	}
	ingress := mapping(object(t, objects, "NetworkPolicy"), "spec")["ingress"].([]any)
	if len(ingress) != 1 {
		t.Fatalf("expected the HTTP rule only: %v", ingress)
	}
	for _, rule := range ingress {
		for _, port := range mapping(rule)["ports"].([]any) {
			if mapping(port)["port"] != 8080 {
				t.Fatalf("TLS port admitted without tlsIngressNamespaces: %v", rule)
			}
		}
	}

	// Without HTTP consumers the TLS rule must still stand on its own.
	objects, err = renderArgs(t,
		"--set", "server.tls.enabled=true", "--set", "server.tls.existingSecret=broker-tls",
		"--set-json", "networkPolicy.ingressNamespaces=[]",
		"--set-json", `networkPolicy.tlsIngressNamespaces=["arc-runners"]`,
	)
	if err != nil {
		t.Fatal(err)
	}
	ingress = mapping(object(t, objects, "NetworkPolicy"), "spec")["ingress"].([]any)
	if len(ingress) != 1 {
		t.Fatalf("expected the TLS rule only: %v", ingress)
	}
	ports := mapping(ingress[0])["ports"].([]any)
	if len(ports) != 1 || mapping(ports[0])["port"] != 8443 {
		t.Fatalf("bad TLS rule ports: %v", ports)
	}
}

func TestInvalidHTTPAddress(t *testing.T) {
	for _, enabled := range []string{"false", "true"} {
		t.Run("TLS enabled="+enabled, func(t *testing.T) {
			_, err := render(t, "server.address=:8443", "server.tls.enabled="+enabled, "server.tls.existingSecret=broker-tls")
			if err == nil || !strings.Contains(err.Error(), "server.address must be :8080") {
				t.Fatalf("expected unsupported HTTP address error, got %v", err)
			}
		})
	}
}

func TestLoopbackHTTPUsesHTTPSForPodAccess(t *testing.T) {
	objects, err := render(t, "server.address=127.0.0.1:8080", "server.tls.enabled=true",
		"server.tls.existingSecret=broker-tls", "server.tls.port=9443", "service.httpsPort=444",
		"networkPolicy.ingressNamespaces={legacy}", "networkPolicy.tlsIngressNamespaces={ci}")
	if err != nil {
		t.Fatal(err)
	}
	var cfg map[string]any
	if err := yaml.Unmarshal([]byte(mapping(object(t, objects, "ConfigMap"), "data")["config.yaml"].(string)), &cfg); err != nil {
		t.Fatal(err)
	}
	if mapping(cfg, "server")["address"] != "127.0.0.1:8080" || mapping(cfg, "server", "tls")["address"] != ":9443" {
		t.Fatalf("listener configuration does not isolate HTTP: %v", cfg["server"])
	}
	container := mapping(object(t, objects, "Deployment"), "spec", "template", "spec")["containers"].([]any)[0].(map[string]any)
	for probe, path := range map[string]string{"livenessProbe": "/healthz", "readinessProbe": "/readyz"} {
		get := mapping(container, probe, "httpGet")
		if get["scheme"] != "HTTPS" || get["port"] != "https" || get["path"] != path {
			t.Fatalf("%s cannot reach the TLS listener: %v", probe, get)
		}
		if get["host"] != nil {
			t.Fatalf("%s must target the Pod IP: %v", probe, get)
		}
	}
	containerPorts := container["ports"].([]any)
	if len(containerPorts) != 1 || mapping(containerPorts[0])["name"] != "https" || mapping(containerPorts[0])["containerPort"] != 9443 {
		t.Fatalf("unexpected container ports: %v", containerPorts)
	}
	servicePorts := mapping(object(t, objects, "Service"), "spec")["ports"].([]any)
	if len(servicePorts) != 1 || mapping(servicePorts[0])["name"] != "https" || mapping(servicePorts[0])["targetPort"] != "https" || mapping(servicePorts[0])["port"] != 444 {
		t.Fatalf("Service must expose only HTTPS: %v", servicePorts)
	}
	ingress := mapping(object(t, objects, "NetworkPolicy"), "spec")["ingress"].([]any)
	if len(ingress) != 1 {
		t.Fatalf("unexpected ingress rules: %v", ingress)
	}
	ports := mapping(ingress[0])["ports"].([]any)
	if len(ports) != 1 || mapping(ports[0])["port"] != 9443 {
		t.Fatalf("HTTP must not be granted by the NetworkPolicy: %v", ports)
	}
}

func TestInvalidLoopbackHTTPValues(t *testing.T) {
	for _, settings := range [][]string{
		{"server.address=127.0.0.1:8080"},
		{"server.address=127.0.0.1:8080", "server.tls.enabled=true", "server.tls.existingSecret=broker-tls", "serviceMonitor.enabled=true"},
	} {
		t.Run(strings.Join(settings, ","), func(t *testing.T) {
			if _, err := render(t, settings...); err == nil {
				t.Fatal("expected unusable loopback configuration to fail rendering")
			}
		})
	}
}

func TestInvalidTLSValues(t *testing.T) {
	for _, settings := range [][]string{
		{"server.tls.enabled=true"},
		{"server.tls.enabled=true", "server.tls.existingSecret=broker-tls", "server.tls.certKey="},
		{"server.tls.enabled=true", "server.tls.existingSecret=broker-tls", "server.tls.keyKey="},
		{"server.tls.enabled=true", "server.tls.existingSecret=broker-tls", "server.tls.port=8080"},
		{"server.tls.enabled=true", "server.tls.existingSecret=broker-tls", "server.tls.port=0"},
		{"server.tls.enabled=true", "server.tls.existingSecret=broker-tls", "server.tls.port=443"},
		{"server.tls.enabled=true", "server.tls.existingSecret=broker-tls", "server.tls.port=65536"},
		{"server.tls.enabled=true", "server.tls.existingSecret=broker-tls", "server.tls.port=not-a-port"},
		{"server.tls.enabled=true", "server.tls.existingSecret=broker-tls", "service.httpsPort=80"},
		{"server.tls.enabled=true", "server.tls.existingSecret=broker-tls", "service.httpsPort=0"},
	} {
		t.Run(strings.Join(settings, ","), func(t *testing.T) {
			if _, err := render(t, settings...); err == nil {
				t.Fatal("expected Helm rendering failure")
			}
		})
	}
}

func TestGSADelegationOptIn(t *testing.T) {
	for _, enabled := range []bool{false, true} {
		var flags []string
		if enabled {
			flags = []string{"gsa.url=https://gsa-onboarding.tibuild.svc:8443", "gsa.caConfigMap=github-token-broker-ca"}
		}
		objects, err := render(t, flags...)
		if err != nil {
			t.Fatal(err)
		}
		cfg := object(t, objects, "ConfigMap")["data"].(map[string]any)["config.yaml"].(string)
		if strings.Contains(cfg, "fallback_pat") {
			t.Fatal("broker configuration still accepts a local PAT")
		}
		if strings.Contains(cfg, "gsa:") != enabled {
			t.Fatal("delegation config is not opt-in")
		}
		pod := mapping(object(t, objects, "Deployment"), "spec", "template", "spec")
		found := false
		for _, v := range pod["volumes"].([]any) {
			if v.(map[string]any)["name"] == "github-fallback-pat" {
				t.Fatal("broker still mounts a local PAT")
			}
			if v.(map[string]any)["name"] == "gsa-ca" {
				found = true
			}
		}
		if found != enabled {
			t.Fatal("delegation trust mount is not opt-in")
		}
	}
}

func TestGSARepositoryPatterns(t *testing.T) {
	for _, patterns := range []string{`[]`, `["example-org/tidb-gsa-*","example-org/*-gsa-*"]`} {
		objects, err := renderArgs(t, "--set", "gsa.url=https://gsa.example.com", "--set-json", "gsa.repositoryPatterns="+patterns)
		if err != nil {
			t.Fatal(err)
		}
		var cfg map[string]any
		if err := yaml.Unmarshal([]byte(mapping(object(t, objects, "ConfigMap"), "data")["config.yaml"].(string)), &cfg); err != nil {
			t.Fatal(err)
		}
		got, _ := mapping(cfg, "gsa")["repository_patterns"].([]any)
		if patterns == `[]` {
			if len(got) != 0 {
				t.Fatalf("URL alone enables repository delegation: %v", got)
			}
		} else if len(got) != 2 || got[0] != "example-org/tidb-gsa-*" || got[1] != "example-org/*-gsa-*" {
			t.Fatalf("GSA repository patterns were not rendered: %v", got)
		}
	}
}

func TestPolicyReaderOptIn(t *testing.T) {
	if _, err := render(t, "management.enabled=true"); err == nil {
		t.Fatal("must require TLS and proof")
	}
	docs, err := render(t, "management.enabled=true", "management.proofSecret=test-proof", "server.tls.enabled=true", "server.tls.existingSecret=machine")
	if err != nil {
		t.Fatal(err)
	}
	var found bool
	for _, d := range docs {
		if d["kind"] == "Service" && mapping(d, "spec")["clusterIP"] == "None" {
			found = true
		}
	}
	if !found {
		t.Fatal("missing headless reader service")
	}
}
