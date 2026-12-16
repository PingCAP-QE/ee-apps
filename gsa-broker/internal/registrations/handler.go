// Package registrations exposes the opt-in, authenticated management API.
package registrations

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/url"
	"os"
	"regexp"
	"strings"
	"time"

	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/credentials"
	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/onboarding"
)

type Reviewer interface {
	ReviewSubject(context.Context, string) (string, error)
}
type Resolver interface {
	Resolve(context.Context, onboarding.Config, string, string) (onboarding.Repository, onboarding.Advisory, error)
}
type Options struct {
	Registry                           *onboarding.Registry
	ConfigFile, LedgerFile, PolicyFile string
	Reviewer                           Reviewer
	Resolver                           Resolver
	Now                                func() time.Time
	Changed                            func()
	Fatal                              func()
}
type Policy struct {
	Operators        []string `json:"operators"`
	Readers          []string `json:"readers"`
	AllowedUpstreams []string `json:"allowed_upstreams"`
	MaxTTLSeconds    int64    `json:"max_ttl_seconds"`
	InviterIDs       []int64  `json:"inviter_user_ids"`
}

var advisoryPath = regexp.MustCompile(`^/([A-Za-z0-9][A-Za-z0-9_.-]{0,99})/([A-Za-z0-9][A-Za-z0-9_.-]{0,99})/security/advisories/(GHSA-[a-z0-9]{4}-[a-z0-9]{4}-[a-z0-9]{4})/?$`)
var operationID = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$`)
var requestKey = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$`)
var safeReason = regexp.MustCompile(`^[a-z0-9_]{1,128}$`)

func ReadPolicy(path string) (Policy, error) {
	var p Policy
	f, err := os.Open(path)
	if err != nil {
		return p, errors.New("management_policy_unavailable")
	}
	defer f.Close()
	data, err := io.ReadAll(io.LimitReader(f, 65537))
	if err != nil || len(data) > 65536 || onboarding.DecodeStrictJSON(data, &p) != nil {
		return p, errors.New("invalid_management_policy")
	}
	if len(p.Operators) == 0 || len(p.AllowedUpstreams) == 0 || p.MaxTTLSeconds <= 0 || p.MaxTTLSeconds > 30*24*60*60 {
		return p, errors.New("invalid_management_policy")
	}
	for _, list := range [][]string{p.Operators, p.Readers} {
		seen := map[string]bool{}
		for _, s := range list {
			if s == "" || len(s) > 512 || strings.ContainsAny(s, " \t\n\r*") || s == "system:anonymous" || seen[s] {
				return p, errors.New("invalid_management_policy")
			}
			seen[s] = true
		}
	}
	seen := map[string]bool{}
	for _, s := range p.AllowedUpstreams {
		if s != "*" {
			if _, _, err := parseAdvisory("https://github.com/" + s + "/security/advisories/GHSA-aaaa-bbbb-cccc"); err != nil {
				return p, err
			}
		}
		key := strings.ToLower(s)
		if seen[key] {
			return p, errors.New("invalid_management_policy")
		}
		seen[key] = true
	}
	ids := map[int64]bool{}
	for _, id := range p.InviterIDs {
		if id <= 0 || ids[id] {
			return p, errors.New("invalid_management_policy")
		}
		ids[id] = true
	}
	return p, nil
}
func contains(values []string, v string) bool {
	for _, s := range values {
		if s == v {
			return true
		}
	}
	return false
}
func (p Policy) allowsRepo(repo string) bool {
	for _, v := range p.AllowedUpstreams {
		if v == "*" || strings.EqualFold(v, repo) {
			return true
		}
	}
	return false
}
func parseAdvisory(raw string) (string, string, error) {
	u, err := url.Parse(raw)
	if err != nil || u.Scheme != "https" || !strings.EqualFold(u.Host, "github.com") || u.User != nil || u.RawQuery != "" || u.ForceQuery || u.Fragment != "" || u.RawPath != "" {
		return "", "", errors.New("invalid_advisory_url")
	}
	parts := advisoryPath.FindStringSubmatch(u.Path)
	if parts == nil {
		return "", "", errors.New("invalid_advisory_url")
	}
	return parts[1] + "/" + parts[2], parts[3], nil
}
func digest(s string) string { x := sha256.Sum256([]byte(s)); return hex.EncodeToString(x[:]) }
func canonicalURL(r onboarding.Registration) string {
	return "https://github.com/" + r.Upstream + "/security/advisories/" + r.GHSA
}

type createRequest struct {
	AdvisoryURL string    `json:"advisory_url"`
	ExpiresAt   time.Time `json:"expires_at"`
}
type View struct {
	ID            string           `json:"id"`
	AdvisoryURL   string           `json:"advisory_url"`
	Upstream      string           `json:"upstream"`
	UpstreamID    int64            `json:"upstream_repo_id"`
	Fork          string           `json:"fork"`
	ForkID        int64            `json:"fork_repo_id"`
	ApprovedBy    string           `json:"approved_by"`
	ApprovedAt    time.Time        `json:"approved_at"`
	ExpiresAt     time.Time        `json:"expires_at"`
	Enabled       bool             `json:"enabled"`
	State         string           `json:"state"`
	ObservedState onboarding.State `json:"observed_state,omitempty"`
	Reason        string           `json:"reason,omitempty"`
	VerifiedAt    *time.Time       `json:"verified_at,omitempty"`
	RevokedBy     string           `json:"revoked_by,omitempty"`
	RevokedAt     *time.Time       `json:"revoked_at,omitempty"`
}

func view(e onboarding.RegistryEntry, record *onboarding.Record, now time.Time) View {
	r := e.Registration
	v := View{ID: r.OperationID, AdvisoryURL: canonicalURL(r), Upstream: r.Upstream, UpstreamID: r.UpstreamID, Fork: r.Fork, ForkID: r.ForkID, ApprovedBy: r.ApprovedBy, ApprovedAt: r.ApprovedAt, ExpiresAt: r.ExpiresAt, Enabled: r.Enabled, State: "pending_reconciliation", RevokedBy: e.RevokedBy, RevokedAt: e.RevokedAt}
	if record != nil {
		v.ObservedState = record.State
		v.State = string(record.State)
		if record.Fingerprint != r.Fingerprint() {
			v.State = "blocked"
			v.Reason = "approval_mismatch"
		} else {
			if record.Reason != "" {
				v.Reason = "reconciliation_incomplete"
				if safeReason.MatchString(record.Reason) {
					v.Reason = record.Reason
				}
			}
			if !record.VerifiedAt.IsZero() {
				t := record.VerifiedAt
				v.VerifiedAt = &t
			}
		}
	}
	if !r.Enabled {
		v.State = "revoked"
	} else if !now.Before(r.ExpiresAt) {
		v.State = "expired"
	}
	return v
}
func write(w http.ResponseWriter, status int, value any) {
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(value)
}
func fail(w http.ResponseWriter, status int) {
	write(w, status, map[string]string{"error": "registration_request_failed"})
}

func NewHandler(opts Options) http.Handler {
	if opts.Now == nil {
		opts.Now = time.Now
	}
	if opts.Resolver == nil {
		opts.Resolver = GitHubResolver{}
	}
	slots := make(chan struct{}, 4)
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Set("Pragma", "no-cache")
		w.Header().Set("X-Content-Type-Options", "nosniff")
		select {
		case slots <- struct{}{}:
			defer func() { <-slots }()
		default:
			fail(w, 503)
			return
		}
		if opts.Registry == nil || opts.Reviewer == nil {
			fail(w, 503)
			return
		}
		p, err := ReadPolicy(opts.PolicyFile)
		if err != nil {
			fail(w, 503)
			return
		}
		headers := r.Header.Values("Authorization")
		if len(headers) != 1 {
			fail(w, 401)
			return
		}
		token, ok := strings.CutPrefix(headers[0], "Bearer ")
		if !ok || token == "" || len(token) > 16384 || strings.ContainsAny(token, " \r\n\t") {
			fail(w, 401)
			return
		}
		ctx, cancel := context.WithTimeout(r.Context(), 25*time.Second)
		defer cancel()
		actor, err := opts.Reviewer.ReviewSubject(ctx, token)
		if err != nil {
			if errors.Is(err, credentials.ErrUnavailable) {
				fail(w, 503)
			} else {
				fail(w, 401)
			}
			return
		}
		operator := contains(p.Operators, actor)
		if !operator && !(r.Method == http.MethodGet && contains(p.Readers, actor)) {
			fail(w, 403)
			return
		}
		if r.URL.RawQuery != "" || r.URL.ForceQuery || r.URL.RawPath != "" {
			fail(w, 400)
			return
		}
		cfg, err := opts.Registry.LoadConfig(opts.ConfigFile)
		if err != nil {
			fail(w, 503)
			return
		}
		onError := func(err error) {
			if errors.Is(err, onboarding.ErrLedgerPersistence) && opts.Fatal != nil {
				opts.Fatal()
			}
			switch {
			case errors.Is(err, onboarding.ErrRegistrationConflict):
				fail(w, 409)
			case errors.Is(err, onboarding.ErrRegistrationNotFound):
				fail(w, 404)
			default:
				fail(w, 503)
			}
		}
		if r.URL.Path == "/v1/registrations" && r.Method == http.MethodPost {
			var input createRequest
			body, err := io.ReadAll(http.MaxBytesReader(w, r.Body, 4096))
			if err != nil || onboarding.DecodeStrictJSON(body, &input) != nil {
				fail(w, 400)
				return
			}
			upstream, ghsa, err := parseAdvisory(input.AdvisoryURL)
			keys := r.Header.Values("Idempotency-Key")
			if err != nil || input.ExpiresAt.IsZero() || len(keys) != 1 || !requestKey.MatchString(keys[0]) {
				fail(w, 400)
				return
			}
			if !p.allowsRepo(upstream) {
				fail(w, 403)
				return
			}
			key := digest(actor + "\x00" + keys[0])
			hash := digest(strings.ToLower(upstream) + "\x00" + ghsa + "\x00" + input.ExpiresAt.UTC().Format(time.RFC3339Nano))
			if entry, found, err := opts.Registry.Replay(key, hash); err != nil {
				onError(err)
				return
			} else if found {
				w.Header().Set("Location", "/v1/registrations/"+entry.Registration.OperationID)
				write(w, 200, view(entry, nil, opts.Now()))
				return
			}
			now := opts.Now().UTC()
			if !input.ExpiresAt.After(now) || input.ExpiresAt.After(now.Add(time.Duration(p.MaxTTLSeconds)*time.Second)) {
				fail(w, 400)
				return
			}
			repo, advisory, err := opts.Resolver.Resolve(ctx, cfg, upstream, ghsa)
			if err != nil {
				fail(w, 502)
				return
			}
			// Do not commit a new approval after cancellation or if it expired
			// while resolving authoritative metadata.
			now = opts.Now().UTC()
			if ctx.Err() != nil || !input.ExpiresAt.After(now) {
				fail(w, 400)
				return
			}
			if repo.ID <= 0 || !strings.EqualFold(repo.FullName, upstream) || advisory.GHSA != ghsa || advisory.State != "draft" || advisory.Fork == nil || !advisory.Fork.Private || advisory.Fork.ID <= 0 || advisory.Fork.ID == repo.ID {
				fail(w, 400)
				return
			}
			ids := append([]int64(nil), p.InviterIDs...)
			if len(ids) == 0 {
				ids = []int64{cfg.AdminID}
			}
			var raw [16]byte
			if _, err = rand.Read(raw[:]); err != nil {
				fail(w, 503)
				return
			}
			reg := onboarding.Registration{OperationID: "reg-" + hex.EncodeToString(raw[:]), ApprovedBy: actor, ApprovedAt: now, ExpiresAt: input.ExpiresAt.UTC(), Enabled: true, UpstreamID: repo.ID, Upstream: repo.FullName, GHSA: ghsa, ForkID: advisory.Fork.ID, Fork: advisory.Fork.FullName, InviterIDs: ids}
			check := cfg
			check.Registrations = []onboarding.Registration{reg}
			if check.Validate() != nil {
				fail(w, 400)
				return
			}
			entry, replayed, err := opts.Registry.Create(reg, key, hash, now)
			if err != nil {
				onError(err)
				return
			}
			if opts.Changed != nil {
				opts.Changed()
			}
			w.Header().Set("Location", "/v1/registrations/"+entry.Registration.OperationID)
			status := 202
			if replayed {
				status = 200
			}
			write(w, status, view(entry, nil, now))
			return
		}
		if !strings.HasPrefix(r.URL.Path, "/v1/registrations/") {
			fail(w, 404)
			return
		}
		parts := strings.Split(strings.TrimPrefix(r.URL.Path, "/v1/registrations/"), "/")
		if len(parts) == 0 || !operationID.MatchString(parts[0]) {
			fail(w, 404)
			return
		}
		entry, err := opts.Registry.Get(parts[0])
		if err != nil {
			onError(err)
			return
		}
		if !p.allowsRepo(entry.Registration.Upstream) {
			fail(w, 403)
			return
		}
		if len(parts) == 2 && parts[1] == "revoke" && r.Method == http.MethodPost {
			if !operator {
				fail(w, 403)
				return
			}
			// Revoke has no body or mutable approval fields.
			body, err := io.ReadAll(http.MaxBytesReader(w, r.Body, 1))
			if err != nil || len(body) > 0 {
				fail(w, 400)
				return
			}
			entry, err = opts.Registry.Revoke(parts[0], actor, opts.Now())
			if err != nil {
				onError(err)
				return
			}
			if opts.Changed != nil {
				opts.Changed()
			}
			write(w, 200, view(entry, nil, opts.Now()))
			return
		}
		if len(parts) != 1 || r.Method != http.MethodGet {
			fail(w, 404)
			return
		}
		var record *onboarding.Record
		info, err := os.Lstat(opts.LedgerFile)
		if err == nil && (!info.Mode().IsRegular() || info.Mode().Perm()&0077 != 0) {
			fail(w, 503)
			return
		}
		if err != nil && !errors.Is(err, os.ErrNotExist) {
			fail(w, 503)
			return
		}
		f, err := os.Open(opts.LedgerFile)
		if err == nil {
			defer f.Close()
			data, readErr := io.ReadAll(io.LimitReader(f, 16*1024*1024+1))
			var records map[string]*onboarding.Record
			if readErr != nil || len(data) > 16*1024*1024 || onboarding.DecodeStrictJSON(data, &records) != nil {
				fail(w, 503)
				return
			}
			record = records[parts[0]]
		} else if !errors.Is(err, os.ErrNotExist) {
			fail(w, 503)
			return
		}
		write(w, 200, view(entry, record, opts.Now()))
	})
}

// GitHubResolver reads metadata only. The controller remains the sole actor
// that adds collaborators or accepts invitations.
type GitHubResolver struct{}

func (GitHubResolver) Resolve(ctx context.Context, cfg onboarding.Config, upstream, ghsa string) (onboarding.Repository, onboarding.Advisory, error) {
	token, err := onboarding.ReadToken(cfg.AdminTokenFile)
	if err != nil {
		return onboarding.Repository{}, onboarding.Advisory{}, err
	}
	client := onboarding.NewClient(token)
	user, err := client.Identity(ctx)
	if err != nil || user.ID != cfg.AdminID {
		return onboarding.Repository{}, onboarding.Advisory{}, errors.New("management_identity_unavailable")
	}
	repo, err := client.Repo(ctx, upstream)
	if err != nil {
		return repo, onboarding.Advisory{}, err
	}
	advisory, err := client.Advisory(ctx, onboarding.Registration{Upstream: repo.FullName, GHSA: ghsa})
	return repo, advisory, err
}
