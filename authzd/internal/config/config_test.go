package config

import (
	"encoding/json"
	"reflect"
	"testing"
)

func TestLoadRequiresPinnedOpenFGAAndCredentialConfiguration(t *testing.T) {
	base := map[string]string{
		"AUTHZD_REGISTRY_PATH":    "/etc/authzd/registry.json",
		"AUTHZD_OPENFGA_URL":      "http://openfga:8080",
		"AUTHZD_OPENFGA_STORE_ID": "01ARZ3NDEKTSV4RRFFQ69G5FAV",
		"AUTHZD_OPENFGA_MODEL_ID": "01ARZ3NDEKTSV4RRFFQ69G5FAV",
		"AUTHZD_CREDENTIAL_MODES": `{"machine":{"header":"authorization","jwks_url":"https://issuer.example/jwks","issuer":"https://issuer.example","audience":"authzd","principal_prefix":"workload:gcp/project/"}}`,
	}
	get := func(name string) string { return base[name] }
	cfg, err := Load(get)
	if err != nil {
		t.Fatalf("Load() error = %v", err)
	}
	if cfg.GRPCAddress != ":9002" || cfg.PrivateAddress != "127.0.0.1:9003" {
		t.Fatalf("default listener addresses = %q/%q", cfg.GRPCAddress, cfg.PrivateAddress)
	}
	base["AUTHZD_GRPC_MTLS_ADDR"] = ":9004"
	if _, err := Load(get); err == nil {
		t.Fatal("accepted incomplete mTLS configuration")
	}
	base["AUTHZD_GRPC_MTLS_CERT_FILE"] = "tls.crt"
	base["AUTHZD_GRPC_MTLS_KEY_FILE"] = "tls.key"
	base["AUTHZD_GRPC_MTLS_CLIENT_CA_FILE"] = "ca.crt"
	base["AUTHZD_GRPC_MTLS_CLIENT_DNS"] = "*.infra.svc"
	if _, err := Load(get); err == nil {
		t.Fatal("accepted a wildcard client identity")
	}
	base["AUTHZD_GRPC_MTLS_CLIENT_DNS"] = "eg-internal-authzd-client.infra.svc"
	if _, err := Load(get); err != nil {
		t.Fatal(err)
	}
	delete(base, "AUTHZD_OPENFGA_MODEL_ID")
	if _, err := Load(get); err == nil {
		t.Fatal("Load() accepted an unpinned OpenFGA model")
	}
}

func TestLoadRejectsMalformedCredentialModes(t *testing.T) {
	values := map[string]string{
		"AUTHZD_REGISTRY_PATH":    "/etc/authzd/registry.json",
		"AUTHZD_OPENFGA_URL":      "http://openfga:8080",
		"AUTHZD_OPENFGA_STORE_ID": "01ARZ3NDEKTSV4RRFFQ69G5FAV",
		"AUTHZD_OPENFGA_MODEL_ID": "01ARZ3NDEKTSV4RRFFQ69G5FAV",
		"AUTHZD_CREDENTIAL_MODES": `{"machine":{"header":"bad header","jwks_url":"https://issuer.example/jwks","issuer":"https://issuer.example","audience":"authzd","principal_prefix":"workload:gcp/project/"}}`,
	}
	if _, err := Load(func(name string) string { return values[name] }); err == nil {
		t.Fatal("Load() accepted invalid credential header")
	}
	values["AUTHZD_CREDENTIAL_MODES"] = `{"machine":{"header":"x-user-id-token","jwks_url":"https://issuer.example/jwks","issuer":"https://issuer.example","audience":"authzd","principal_prefix":"workload:gcp/project/"}}`
	if _, err := Load(func(name string) string { return values[name] }); err == nil {
		t.Fatal("Load() accepted an identity claim header as a token header")
	}
}

func TestLoadRejectsUnknownCredentialConfigurationFields(t *testing.T) {
	values := map[string]string{
		"AUTHZD_REGISTRY_PATH":    "/etc/authzd/registry.json",
		"AUTHZD_OPENFGA_URL":      "http://openfga:8080",
		"AUTHZD_OPENFGA_STORE_ID": "01ARZ3NDEKTSV4RRFFQ69G5FAV",
		"AUTHZD_OPENFGA_MODEL_ID": "01ARZ3NDEKTSV4RRFFQ69G5FAV",
		"AUTHZD_CREDENTIAL_MODES": `{"machine":{"header":"authorization","jwks_url":"https://issuer.example/jwks","issuer":"https://issuer.example","audience":"authzd","principal_prefix":"workload:gcp/project/","allow_unverified":true}}`,
	}
	if _, err := Load(func(name string) string { return values[name] }); err == nil {
		t.Fatal("Load() accepted an unknown credential security field")
	}
}

func TestBrowserAndMachineTrustDomains(t *testing.T) {
	browser := Credential{Header: "x-forwarded-id-token", Issuer: "https://accounts.google.com", Audience: "browser-client", JWKSURL: "https://example.com/keys", PrincipalPrefix: "user:https://accounts.google.com|"}
	machine := Credential{Header: "authorization", Issuer: browser.Issuer, Audience: "prow.tidb.net", JWKSURL: browser.JWKSURL, PrincipalPrefix: "workload:gcp/"}
	for _, tc := range []struct {
		name   string
		change func(*Credential, *Credential)
		valid  bool
	}{
		{"distinct", func(b, m *Credential) {}, true},
		{"browser workspace", func(b, m *Credential) { b.GoogleWorkspaceDomain = "example.com" }, true},
		{"machine workspace", func(b, m *Credential) { m.GoogleWorkspaceDomain = "example.com" }, false},
		{"shared header", func(b, m *Credential) { b.Header = "AUTHORIZATION" }, false},
		{"shared token audience", func(b, m *Credential) { m.Audience = b.Audience }, false},
		{"machine audience list", func(b, m *Credential) { m.Audience = ""; m.Audiences = []string{"prow.tidb.net", "prow.pingcap.net"} }, true},
		{"overlap in machine list", func(b, m *Credential) { m.Audience = ""; m.Audiences = []string{"prow.tidb.net", b.Audience} }, false},
		{"overlap in browser list", func(b, m *Credential) { b.Audience = ""; b.Audiences = []string{"other-browser", m.Audience} }, false},
		{"overlapping lists", func(b, m *Credential) {
			b.Audience = ""
			m.Audience = ""
			b.Audiences = []string{"browser", "shared"}
			m.Audiences = []string{"machine", "shared"}
		}, false},
		{"disjoint lists", func(b, m *Credential) {
			b.Audience = ""
			m.Audience = ""
			b.Audiences = []string{"browser-1", "browser-2"}
			m.Audiences = []string{"prow.tidb.net", "prow.pingcap.net"}
		}, true},
		{"browser uses email", func(b, m *Credential) { b.SubjectClaim = "email" }, false},
		{"browser as workload", func(b, m *Credential) { b.PrincipalPrefix = m.PrincipalPrefix }, false},
		{"machine as user", func(b, m *Credential) { m.PrincipalPrefix = b.PrincipalPrefix }, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			b, m := browser, machine
			tc.change(&b, &m)
			raw, err := json.Marshal(map[string]Credential{"browser": b, "machine": m})
			if err != nil {
				t.Fatal(err)
			}
			_, err = Load(func(name string) string {
				switch name {
				case "AUTHZD_CREDENTIAL_MODES":
					return string(raw)
				case "AUTHZD_DECISION_MODE":
					return ""
				default:
					return "configured"
				}
			})
			if (err == nil) != tc.valid {
				t.Fatalf("Load error = %v, want valid=%t", err, tc.valid)
			}
		})
	}
}

func TestLoadDecisionMode(t *testing.T) {
	base := map[string]string{
		"AUTHZD_REGISTRY_PATH":    "/etc/authzd/registry.json",
		"AUTHZD_OPENFGA_URL":      "http://openfga:8080",
		"AUTHZD_OPENFGA_STORE_ID": "01ARZ3NDEKTSV4RRFFQ69G5FAV",
		"AUTHZD_OPENFGA_MODEL_ID": "01ARZ3NDEKTSV4RRFFQ69G5FAV",
		"AUTHZD_CREDENTIAL_MODES": `{"machine":{"header":"authorization","jwks_url":"https://issuer.example/jwks","issuer":"https://issuer.example","audience":"authzd","principal_prefix":"workload:gcp/project/"}}`,
	}
	get := func(name string) string { return base[name] }

	cfg, err := Load(get)
	if err != nil {
		t.Fatalf("Load() error = %v", err)
	}
	if cfg.DecisionMode != "enforce" {
		t.Fatalf("default DecisionMode = %q, want enforce", cfg.DecisionMode)
	}
	for _, mode := range []string{"off", "observe", "shadow", "enforce"} {
		base["AUTHZD_DECISION_MODE"] = mode
		cfg, err := Load(get)
		if err != nil {
			t.Fatalf("Load(mode=%q) error = %v", mode, err)
		}
		if cfg.DecisionMode != mode {
			t.Fatalf("DecisionMode = %q, want %q", cfg.DecisionMode, mode)
		}
	}
	for _, mode := range []string{"allow", "ON", "Enforce ", "disabled"} {
		base["AUTHZD_DECISION_MODE"] = mode
		if _, err := Load(get); err == nil {
			t.Fatalf("Load() accepted decision mode %q", mode)
		}
	}
}

func TestLoadAcceptsAKubernetesCredentialMode(t *testing.T) {
	base := map[string]string{
		"AUTHZD_REGISTRY_PATH":    "/etc/authzd/registry.json",
		"AUTHZD_OPENFGA_URL":      "http://openfga:8080",
		"AUTHZD_OPENFGA_STORE_ID": "01ARZ3NDEKTSV4RRFFQ69G5FAV",
		"AUTHZD_OPENFGA_MODEL_ID": "01ARZ3NDEKTSV4RRFFQ69G5FAV",
		"AUTHZD_CREDENTIAL_MODES": `{"kubernetes":{"kind":"kubernetes","header":"authorization","principal_prefix":"workload:kubernetes/"}}`,
	}
	load := func() (Config, error) { return Load(func(name string) string { return base[name] }) }

	cfg, err := load()
	if err != nil {
		t.Fatalf("Load() error = %v", err)
	}
	if cfg.KubernetesAPIURL != "https://kubernetes.default.svc" {
		t.Fatalf("KubernetesAPIURL = %q", cfg.KubernetesAPIURL)
	}
	if cfg.Credentials["kubernetes"].Kind != "kubernetes" {
		t.Fatalf("kind = %q", cfg.Credentials["kubernetes"].Kind)
	}

	base["AUTHZD_CREDENTIAL_MODES"] = `{"kubernetes":{"kind":"kubernetes","header":"authorization","principal_prefix":"serviceaccount:"}}`
	if _, err := load(); err == nil {
		t.Fatal("Load() accepted a non-workload principal for kubernetes mode")
	}

	base["AUTHZD_CREDENTIAL_MODES"] = `{"x":{"kind":"bogus","header":"authorization","principal_prefix":"workload:kubernetes/"}}`
	if _, err := load(); err == nil {
		t.Fatal("Load() accepted an unknown credential kind")
	}
}

func TestLoadAudienceConfiguration(t *testing.T) {
	for _, tc := range []struct {
		name      string
		audience  string
		audiences []string
		valid     bool
		want      []string
	}{
		{name: "legacy scalar", audience: "prow.tidb.net", valid: true, want: []string{"prow.tidb.net"}},
		{name: "migration list", audiences: []string{"prow.tidb.net", "prow.pingcap.net"}, valid: true, want: []string{"prow.tidb.net", "prow.pingcap.net"}},
		{name: "missing"},
		{name: "both forms", audience: "prow.tidb.net", audiences: []string{"prow.pingcap.net"}},
		{name: "empty list entry", audiences: []string{"prow.tidb.net", ""}},
		{name: "whitespace list entry", audiences: []string{"prow.tidb.net", " prow.pingcap.net"}},
		{name: "whitespace scalar", audience: " "},
	} {
		t.Run(tc.name, func(t *testing.T) {
			credential := Credential{Header: "authorization", Issuer: "https://accounts.google.com", JWKSURL: "https://www.googleapis.com/oauth2/v3/certs", PrincipalPrefix: "workload:google/sub/", Audience: tc.audience, Audiences: tc.audiences}
			raw, err := json.Marshal(map[string]Credential{"machine": credential})
			if err != nil {
				t.Fatal(err)
			}
			cfg, err := Load(func(name string) string {
				switch name {
				case "AUTHZD_CREDENTIAL_MODES":
					return string(raw)
				case "AUTHZD_DECISION_MODE":
					return "enforce"
				default:
					return "configured"
				}
			})
			if (err == nil) != tc.valid {
				t.Fatalf("Load() error = %v, want valid=%t", err, tc.valid)
			}
			if tc.valid && !reflect.DeepEqual(cfg.Credentials["machine"].AudienceValues(), tc.want) {
				t.Fatalf("audiences = %v, want %v", cfg.Credentials["machine"].AudienceValues(), tc.want)
			}
		})
	}
}
