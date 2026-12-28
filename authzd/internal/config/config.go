package config

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"slices"
	"strings"
)

type Credential struct {
	Header string `json:"header"`
	// Kind selects how the token is verified: "jwt" (default) uses the issuer's
	// published keys; "kubernetes" asks the API server with a TokenReview, which
	// is what a ServiceAccount token needs.
	Kind            string   `json:"kind,omitempty"`
	JWKSURL         string   `json:"jwks_url"`
	Issuer          string   `json:"issuer"`
	Audience        string   `json:"audience,omitempty"`
	Audiences       []string `json:"audiences,omitempty"`
	PrincipalPrefix string   `json:"principal_prefix"`
	SubjectClaim    string   `json:"subject_claim,omitempty"`
	// GoogleWorkspaceDomain enables request-scoped membership in the
	// corresponding team for users verified by the browser credential.
	GoogleWorkspaceDomain string `json:"google_workspace_domain,omitempty"`
}

// AudienceValues preserves the legacy single-audience configuration. Load
// rejects configurations that set both forms, so neither silently wins.
func (c Credential) AudienceValues() []string {
	if c.Audience != "" {
		return []string{c.Audience}
	}
	return slices.Clone(c.Audiences)
}

type GRPCMTLS struct {
	Address, CertFile, KeyFile, ClientCAFile, ClientDNS string
}

type Config struct {
	MTLS            GRPCMTLS
	GRPCAddress     string
	PrivateAddress  string
	RegistryPath    string
	ResourceCatalog string
	OpenFGAURL      string
	OpenFGAStoreID  string
	OpenFGAModelID  string
	OpenFGAAPIToken string
	DecisionMode    string
	Credentials     map[string]Credential
	// TokenReview client for the "kubernetes" credential mode.
	KubernetesAPIURL    string
	KubernetesTokenFile string
	KubernetesCAFile    string
}

func Load(getenv func(string) string) (Config, error) {
	cfg := Config{
		MTLS: GRPCMTLS{
			Address:      getenv("AUTHZD_GRPC_MTLS_ADDR"),
			CertFile:     getenv("AUTHZD_GRPC_MTLS_CERT_FILE"),
			KeyFile:      getenv("AUTHZD_GRPC_MTLS_KEY_FILE"),
			ClientCAFile: getenv("AUTHZD_GRPC_MTLS_CLIENT_CA_FILE"),
			ClientDNS:    getenv("AUTHZD_GRPC_MTLS_CLIENT_DNS"),
		},
		GRPCAddress:         defaultValue(getenv("AUTHZD_GRPC_ADDR"), ":9002"),
		PrivateAddress:      defaultValue(getenv("AUTHZD_PRIVATE_ADDR"), "127.0.0.1:9003"),
		RegistryPath:        getenv("AUTHZD_REGISTRY_PATH"),
		ResourceCatalog:     getenv("AUTHZD_RESOURCE_CATALOG"),
		OpenFGAURL:          getenv("AUTHZD_OPENFGA_URL"),
		OpenFGAStoreID:      getenv("AUTHZD_OPENFGA_STORE_ID"),
		OpenFGAModelID:      getenv("AUTHZD_OPENFGA_MODEL_ID"),
		OpenFGAAPIToken:     getenv("AUTHZD_OPENFGA_API_TOKEN"),
		DecisionMode:        defaultValue(getenv("AUTHZD_DECISION_MODE"), "enforce"),
		KubernetesAPIURL:    defaultValue(getenv("AUTHZD_KUBERNETES_API_URL"), "https://kubernetes.default.svc"),
		KubernetesTokenFile: defaultValue(getenv("AUTHZD_KUBERNETES_TOKEN_FILE"), "/var/run/secrets/kubernetes.io/serviceaccount/token"),
		KubernetesCAFile:    defaultValue(getenv("AUTHZD_KUBERNETES_CA_FILE"), "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"),
	}
	if m := cfg.MTLS; m != (GRPCMTLS{}) {
		if m.Address == "" || m.CertFile == "" || m.KeyFile == "" || m.ClientCAFile == "" || m.ClientDNS == "" {
			return Config{}, errors.New("AUTHZD_GRPC_MTLS requires ADDR, CERT_FILE, KEY_FILE, CLIENT_CA_FILE and CLIENT_DNS together")
		}
		if strings.ContainsAny(m.ClientDNS, "*, /\\\t\r\n") {
			return Config{}, errors.New("AUTHZD_GRPC_MTLS_CLIENT_DNS must be one exact DNS name")
		}
	}
	credentialsJSON := getenv("AUTHZD_CREDENTIAL_MODES")
	if strings.TrimSpace(credentialsJSON) != "" {
		decoder := json.NewDecoder(bytes.NewBufferString(credentialsJSON))
		decoder.DisallowUnknownFields()
		if err := decoder.Decode(&cfg.Credentials); err != nil {
			return Config{}, errors.New("AUTHZD_CREDENTIAL_MODES must be a JSON object")
		}
		if err := decoder.Decode(new(any)); !errors.Is(err, io.EOF) {
			return Config{}, errors.New("AUTHZD_CREDENTIAL_MODES must contain one JSON object")
		}
	}
	switch cfg.DecisionMode {
	case "off", "observe", "shadow", "enforce":
	default:
		return Config{}, errors.New("AUTHZD_DECISION_MODE must be off, observe, shadow, or enforce")
	}
	if cfg.RegistryPath == "" || cfg.OpenFGAURL == "" || cfg.OpenFGAStoreID == "" || cfg.OpenFGAModelID == "" || len(cfg.Credentials) == 0 {
		return Config{}, errors.New("registry, OpenFGA endpoint/store/model, and credential modes are required")
	}
	for mode, credential := range cfg.Credentials {
		if strings.TrimSpace(mode) == "" || !validCredentialHeader(credential.Header) || credential.PrincipalPrefix == "" {
			return Config{}, fmt.Errorf("credential mode %q is incomplete", mode)
		}
		if credential.GoogleWorkspaceDomain != "" && (mode != "browser" || credential.Kind == "kubernetes") {
			return Config{}, errors.New("google_workspace_domain requires the browser JWT credential")
		}
		switch credential.Kind {
		case "", "jwt":
			if credential.JWKSURL == "" || credential.Issuer == "" || len(credential.AudienceValues()) == 0 {
				return Config{}, fmt.Errorf("credential mode %q is incomplete", mode)
			}
			if credential.Audience != "" && len(credential.Audiences) > 0 {
				return Config{}, fmt.Errorf("credential mode %q must set audience or audiences, not both", mode)
			}
			for _, audience := range credential.AudienceValues() {
				if audience == "" || strings.TrimSpace(audience) != audience {
					return Config{}, fmt.Errorf("credential mode %q has an invalid audience", mode)
				}
			}
		case "kubernetes":
			if !strings.HasPrefix(credential.PrincipalPrefix, "workload:") {
				return Config{}, fmt.Errorf("credential mode %q: kubernetes mode requires a workload: principal", mode)
			}
		default:
			return Config{}, fmt.Errorf("credential mode %q has unknown kind %q", mode, credential.Kind)
		}
	}
	browser, hasBrowser := cfg.Credentials["browser"]
	machine, hasMachine := cfg.Credentials["machine"]
	if hasBrowser && (!strings.HasPrefix(browser.PrincipalPrefix, "user:") ||
		(browser.SubjectClaim != "" && browser.SubjectClaim != "sub")) {
		return Config{}, errors.New("browser mode requires a user principal based on the signed sub claim")
	}
	if hasMachine && !strings.HasPrefix(machine.PrincipalPrefix, "workload:") {
		return Config{}, errors.New("machine mode requires a workload principal")
	}
	if hasBrowser && hasMachine {
		if strings.EqualFold(browser.Header, machine.Header) {
			return Config{}, errors.New("browser and machine modes require separate token headers")
		}
		if browser.Issuer == machine.Issuer {
			for _, audience := range browser.AudienceValues() {
				if slices.Contains(machine.AudienceValues(), audience) {
					return Config{}, errors.New("browser and machine modes from the same issuer require distinct audiences")
				}
			}
		}
	}
	return cfg, nil
}

func validCredentialHeader(header string) bool {
	lower := strings.ToLower(header)
	if !validHeader(header) || strings.HasPrefix(lower, "x-user-") || strings.HasPrefix(lower, "x-tenant-") {
		return false
	}
	return true
}

func validHeader(header string) bool {
	if header == "" {
		return false
	}
	for _, r := range header {
		if (r >= 'a' && r <= 'z') || (r >= 'A' && r <= 'Z') || (r >= '0' && r <= '9') || strings.ContainsRune("!#$%&'*+-.^_`|~", r) {
			continue
		}
		return false
	}
	return true
}

func defaultValue(value, fallback string) string {
	if value == "" {
		return fallback
	}
	return value
}
