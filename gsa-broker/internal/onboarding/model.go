package onboarding

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"regexp"
	"strings"
	"time"
)

type Config struct {
	Discovery           []DiscoveryPolicy `json:"discovery,omitempty"`
	BotID               int64             `json:"bot_user_id"`
	AdminID             int64             `json:"admin_user_id"`
	AdminTokenFile      string            `json:"admin_token_file"`
	InvitationTokenFile string            `json:"invitation_token_file"`
	SourceTokenFile     string            `json:"source_token_file"`
	Registrations       []Registration    `json:"registrations"`
}

// Registration is an operator-approved input, never populated from an event
// supplied by candidate code. Changing its immutable fields needs a new ID.
type Registration struct {
	OperationID string    `json:"operation_id"`
	ApprovedBy  string    `json:"approved_by"`
	ApprovedAt  time.Time `json:"approved_at"`
	ExpiresAt   time.Time `json:"expires_at"`
	Enabled     bool      `json:"enabled"`
	UpstreamID  int64     `json:"upstream_repo_id"`
	Upstream    string    `json:"upstream"`
	GHSA        string    `json:"ghsa"`
	ForkID      int64     `json:"fork_repo_id"`
	Fork        string    `json:"fork"`
	InviterIDs  []int64   `json:"inviter_user_ids"`
}

func (r Registration) Scope() string { return fmt.Sprintf("%d/%s", r.UpstreamID, r.GHSA) }
func (r Registration) Fingerprint() string {
	r.Enabled = false // desired revocation is mutable; approval inputs are not.
	data, _ := json.Marshal(r)
	h := sha256.Sum256(data)
	return hex.EncodeToString(h[:])
}

var slug = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$`)
var ghsa = regexp.MustCompile(`^GHSA-[a-z0-9]{4}-[a-z0-9]{4}-[a-z0-9]{4}$`)

func repositoryName(value string) bool {
	parts := strings.Split(value, "/")
	return len(parts) == 2 && slug.MatchString(parts[0]) && slug.MatchString(parts[1])
}

func LoadConfig(path string) (Config, error) {
	var cfg Config
	data, err := os.ReadFile(path)
	if err != nil {
		return cfg, errors.New("config_unavailable")
	}
	return ParseConfig(data)
}

// ParseConfig validates a complete source version without opening credential files.
func ParseConfig(data []byte) (Config, error) {
	var cfg Config
	if err := uniqueJSONKeys(data); err != nil {
		return cfg, errors.New("invalid_config_json")
	}
	dec := json.NewDecoder(strings.NewReader(string(data)))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&cfg); err != nil {
		return cfg, errors.New("invalid_config")
	}
	var extra any
	if err := dec.Decode(&extra); err != io.EOF {
		return cfg, errors.New("trailing_config_data")
	}
	return cfg, cfg.Validate()
}

func uniqueJSONKeys(data []byte) error {
	d := json.NewDecoder(strings.NewReader(string(data)))
	var value func(int) error
	value = func(depth int) error {
		if depth > 64 {
			return errors.New("json_too_deep")
		}
		token, err := d.Token()
		if err != nil {
			return err
		}
		delim, compound := token.(json.Delim)
		if !compound {
			return nil
		}
		switch delim {
		case '{':
			seen := map[string]bool{}
			for d.More() {
				key, err := d.Token()
				if err != nil {
					return err
				}
				name, ok := key.(string)
				if !ok || seen[name] {
					return errors.New("duplicate_json_key")
				}
				seen[name] = true
				if err := value(depth + 1); err != nil {
					return err
				}
			}
		case '[':
			for d.More() {
				if err := value(depth + 1); err != nil {
					return err
				}
			}
		default:
			return errors.New("invalid_json_delimiter")
		}
		_, err = d.Token()
		return err
	}
	if err := value(0); err != nil {
		return err
	}
	if _, err := d.Token(); err != io.EOF {
		return errors.New("trailing_json_data")
	}
	return nil
}

func (cfg Config) Validate() error {
	if cfg.BotID <= 0 || cfg.AdminID <= 0 || cfg.BotID == cfg.AdminID {
		return errors.New("invalid_identity_policy")
	}
	paths := map[string]bool{}
	for _, path := range []string{cfg.AdminTokenFile, cfg.InvitationTokenFile, cfg.SourceTokenFile} {
		if path == "" || paths[path] {
			return errors.New("distinct_credential_files_required")
		}
		paths[path] = true
	}
	seen := map[int64]bool{}
	names := map[string]bool{}
	for _, p := range cfg.Discovery {
		name := strings.ToLower(p.Upstream)
		if !p.valid() || seen[p.UpstreamID] || names[name] {
			return errors.New("invalid_discovery_policy")
		}
		seen[p.UpstreamID], names[name] = true, true
	}
	ops, scopes := map[string]bool{}, map[string]bool{}
	for _, r := range cfg.Registrations {
		if err := r.validate(); err != nil {
			return err
		}
		if ops[r.OperationID] || scopes[r.Scope()] {
			return errors.New("duplicate_registration")
		}
		ops[r.OperationID], scopes[r.Scope()] = true, true
	}
	return nil
}

func (r Registration) validate() error {
	if !slug.MatchString(r.OperationID) || r.ApprovedBy == "" || !repositoryName(r.Upstream) || !repositoryName(r.Fork) ||
		!ghsa.MatchString(r.GHSA) || r.UpstreamID <= 0 || r.ForkID <= 0 || r.UpstreamID == r.ForkID ||
		r.ApprovedAt.IsZero() || !r.ExpiresAt.After(r.ApprovedAt) || len(r.InviterIDs) == 0 {
		return errors.New("invalid_registration")
	}
	ids := map[int64]bool{}
	for _, id := range r.InviterIDs {
		if id <= 0 || ids[id] {
			return errors.New("invalid_inviter_policy")
		}
		ids[id] = true
	}
	return nil
}

type State string

const (
	Registered         State = "registered"
	Granting           State = "granting"
	AwaitingAcceptance State = "awaiting_acceptance"
	AccessReady        State = "access_ready"
	Revoked            State = "revoked"
	Blocked            State = "blocked"
)

type Event struct {
	At        time.Time `json:"at"`
	Action    string    `json:"action"`
	Status    int       `json:"status,omitempty"`
	RequestID string    `json:"request_id,omitempty"`
}

type Record struct {
	Lease                       *Lease       `json:"lease,omitempty"`
	Registration                Registration `json:"registration"`
	Fingerprint                 string       `json:"fingerprint"`
	BotID                       int64        `json:"bot_user_id"`
	State                       State        `json:"state"`
	Reason                      string       `json:"reason,omitempty"`
	GrantAttemptAt              time.Time    `json:"grant_attempt_at,omitempty"`
	ManagedGrant                bool         `json:"managed_grant"`
	InvitationID                int64        `json:"invitation_id,omitempty"`
	RetryAt                     time.Time    `json:"retry_at,omitempty"`
	VerifiedAt                  time.Time    `json:"verified_at,omitempty"`
	SourceCredentialFingerprint string       `json:"source_credential_fingerprint,omitempty"`
	Events                      []Event      `json:"events"`
}

// CredentialFingerprint binds readiness to a high-entropy credential without
// persisting the credential itself. It must never be used as an API credential.
func CredentialFingerprint(token string) string {
	sum := sha256.Sum256([]byte(token))
	return hex.EncodeToString(sum[:])
}
