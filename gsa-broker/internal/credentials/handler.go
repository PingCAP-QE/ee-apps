// Package credentials provides the internal, authenticated source credential
// endpoint. Registration and collaborator control remain owned by onboarding.
package credentials

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"os"
	"strings"
	"time"

	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/onboarding"
)

// ReadinessMaxAge expires controller checks; the listener leaves two thirds
// of that window for reconciliation and upstream request latency.
const ReadinessMaxAge = 3 * time.Minute
const MaxReconcileInterval = ReadinessMaxAge / 3

// ErrUnavailable distinguishes dependency outages from rejected identities.
// It is sanitized and must not wrap upstream bodies or credentials.
var ErrUnavailable = errors.New("credential_dependency_unavailable")

var errSourceDenied = errors.New("source_not_authorized")

type Identity struct {
	Namespace      string `json:"namespace"`
	ServiceAccount string `json:"service_account"`
}
type Policy struct {
	Relay   Identity   `json:"relay"`
	Callers []Identity `json:"callers"`
}
type Reviewer interface {
	Review(context.Context, string) (Identity, error)
}
type Source interface {
	Identity(context.Context) (onboarding.User, error)
	Repo(context.Context, string) (onboarding.Repository, error)
	Advisory(context.Context, onboarding.Registration) (onboarding.Advisory, error)
}
type Options struct {
	ConfigFile, LedgerFile, PolicyFile string
	LoadConfig                         func(string) (onboarding.Config, error)
	AuthorizationLease                 func() func()
	Reviewer                           Reviewer
	NewSource                          func(string) Source
	Now                                func() time.Time
}

func NewHandler(opts Options) http.Handler {
	if opts.Now == nil {
		opts.Now = time.Now
	}
	if opts.NewSource == nil {
		opts.NewSource = func(token string) Source { return onboarding.NewClient(token) }
	}
	// Bound expensive live GitHub/TokenReview operations without storing tokens.
	slots := make(chan struct{}, 4)
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Set("Pragma", "no-cache")
		w.Header().Set("Content-Type", "application/json")
		if r.URL.Path == "/healthz" && r.Method == http.MethodGet {
			w.Write([]byte(`{"status":"ok"}`))
			return
		}
		if r.URL.Path != "/v1/source-credential" || r.Method != http.MethodPost {
			deny(w, http.StatusNotFound)
			return
		}
		select {
		case slots <- struct{}{}:
			defer func() { <-slots }()
		default:
			deny(w, http.StatusServiceUnavailable)
			return
		}
		ctx, cancel := context.WithTimeout(r.Context(), 25*time.Second)
		defer cancel()
		policy, err := loadPolicy(opts.PolicyFile)
		if err != nil || opts.Reviewer == nil {
			deny(w, http.StatusServiceUnavailable)
			return
		}
		relayToken, ok := strings.CutPrefix(r.Header.Get("Authorization"), "Bearer ")
		if !ok || relayToken == "" {
			deny(w, http.StatusUnauthorized)
			return
		}
		relay, err := opts.Reviewer.Review(ctx, relayToken)
		if err != nil || relay != policy.Relay {
			denyDependency(w, err, http.StatusUnauthorized)
			return
		}
		caller, err := opts.Reviewer.Review(ctx, r.Header.Get("X-GSA-Caller-Token"))
		if err != nil || !allowed(policy.Callers, caller) {
			denyDependency(w, err, http.StatusForbidden)
			return
		}
		var req struct {
			Repo string `json:"repo"`
		}
		dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, 4096))
		dec.DisallowUnknownFields()
		if dec.Decode(&req) != nil || dec.Decode(new(any)) != io.EOF || req.Repo == "" {
			deny(w, http.StatusBadRequest)
			return
		}
		if opts.AuthorizationLease != nil {
			unlock := opts.AuthorizationLease()
			defer unlock()
		}
		cfg, reg, token, err := readyRegistration(opts, req.Repo)
		if err != nil {
			denyDependency(w, err, http.StatusForbidden)
			return
		}
		source := opts.NewSource(token)
		if err := verifySource(ctx, source, cfg.BotID, reg); err != nil {
			denyDependency(w, err, http.StatusForbidden)
			return
		}
		// A concurrent config/ledger change must not reuse the approval checked
		// before the live GitHub calls. Token rotation also requires a new check.
		latest, latestReg, currentToken, err := readyRegistration(opts, req.Repo)
		if err != nil || latest.BotID != cfg.BotID || latest.SourceTokenFile != cfg.SourceTokenFile || latestReg.Fingerprint() != reg.Fingerprint() || currentToken != token {
			denyDependency(w, err, http.StatusForbidden)
			return
		}
		json.NewEncoder(w).Encode(struct {
			Token  string `json:"token"`
			Source string `json:"source"`
		}{token, "gsa"})
	})
}

func deny(w http.ResponseWriter, status int) {
	w.WriteHeader(status)
	// No registration names, upstream error bodies, tokens or caller proofs.
	w.Write([]byte(`{"error":"credential_unavailable"}`))
}

func loadPolicy(path string) (Policy, error) {
	var p Policy
	data, err := os.ReadFile(path)
	if err != nil {
		return p, err
	}
	d := json.NewDecoder(strings.NewReader(string(data)))
	d.DisallowUnknownFields()
	if d.Decode(&p) != nil || d.Decode(new(any)) != io.EOF || p.Relay.Namespace == "" || p.Relay.ServiceAccount == "" || len(p.Callers) == 0 {
		return p, errors.New("invalid_policy")
	}
	for _, c := range p.Callers {
		if c.Namespace == "" || c.ServiceAccount == "" || c == p.Relay {
			return p, errors.New("invalid_policy")
		}
	}
	return p, nil
}

func allowed(callers []Identity, caller Identity) bool {
	for _, c := range callers {
		if c == caller {
			return true
		}
	}
	return false
}

func readyRegistration(opts Options, repo string) (onboarding.Config, onboarding.Registration, string, error) {
	fail := errors.New("registration_not_ready")
	load := opts.LoadConfig
	if load == nil {
		load = onboarding.LoadConfig
	}
	cfg, err := load(opts.ConfigFile)
	if err != nil {
		return cfg, onboarding.Registration{}, "", fail
	}
	var reg onboarding.Registration
	count := 0
	for _, r := range cfg.Registrations {
		if strings.EqualFold(r.Fork, repo) {
			reg = r
			count++
		}
	}
	now := opts.Now()
	if count != 1 || !reg.Enabled || !now.Before(reg.ExpiresAt) || reg.ApprovedAt.After(now.Add(30*time.Second)) {
		return cfg, reg, "", fail
	}
	info, err := os.Lstat(opts.LedgerFile)
	if err != nil || !info.Mode().IsRegular() || info.Mode().Perm()&0077 != 0 {
		return cfg, reg, "", fail
	}
	data, err := os.ReadFile(opts.LedgerFile)
	var records map[string]*onboarding.Record
	if err != nil || json.Unmarshal(data, &records) != nil {
		return cfg, reg, "", fail
	}
	record := records[reg.OperationID]
	if record == nil || record.State != onboarding.AccessReady || record.Reason != "" || record.BotID != cfg.BotID || record.Fingerprint != reg.Fingerprint() || record.Registration.Fingerprint() != reg.Fingerprint() || record.VerifiedAt.IsZero() || record.VerifiedAt.After(now.Add(30*time.Second)) || now.Sub(record.VerifiedAt) > ReadinessMaxAge {
		return cfg, reg, "", fail
	}
	token, err := onboarding.ReadToken(cfg.SourceTokenFile)
	if err != nil {
		return cfg, reg, "", ErrUnavailable
	}
	if record.SourceCredentialFingerprint == "" || record.SourceCredentialFingerprint != onboarding.CredentialFingerprint(token) {
		return cfg, reg, "", fail
	}
	return cfg, reg, token, nil
}

// dependencyError preserves availability failures without leaking upstream data.
func dependencyError(err error) error {
	var api *onboarding.APIError
	if errors.As(err, &api) && api.RetryAt.IsZero() && (api.Status == 401 || api.Status == 403 || api.Status == 404) {
		return errSourceDenied
	}
	return ErrUnavailable
}

func denyDependency(w http.ResponseWriter, err error, deniedStatus int) {
	if errors.Is(err, ErrUnavailable) {
		deny(w, http.StatusServiceUnavailable)
		return
	}
	deny(w, deniedStatus)
}

func verifySource(ctx context.Context, source Source, botID int64, reg onboarding.Registration) error {
	u, err := source.Identity(ctx)
	if err != nil {
		return dependencyError(err)
	}
	if u.ID != botID {
		return errSourceDenied
	}
	upstream, err := source.Repo(ctx, reg.Upstream)
	if err != nil {
		return dependencyError(err)
	}
	if upstream.ID != reg.UpstreamID || upstream.FullName != reg.Upstream {
		return errSourceDenied
	}
	a, err := source.Advisory(ctx, reg)
	if err != nil {
		return dependencyError(err)
	}
	if a.GHSA != reg.GHSA || a.State != "draft" || a.Fork == nil || a.Fork.ID != reg.ForkID || a.Fork.FullName != reg.Fork || !a.Fork.Private {
		return errSourceDenied
	}
	member := false
	for _, user := range a.Users {
		if user.ID == botID {
			member = true
		}
	}
	if !member {
		return errSourceDenied
	}
	fork, err := source.Repo(ctx, reg.Fork)
	if err != nil {
		return dependencyError(err)
	}
	if fork.ID != reg.ForkID || fork.FullName != reg.Fork || !fork.Private {
		return errSourceDenied
	}
	return nil
}
