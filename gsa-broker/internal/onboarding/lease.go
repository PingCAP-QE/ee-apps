package onboarding

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"strings"
	"time"
)

// DiscoveryPolicy is opt-in and pins the trusted repository independently of
// its mutable name. Source caller restrictions still come from credential-policy.
type DiscoveryPolicy struct {
	Upstream     string            `json:"upstream"`
	UpstreamID   int64             `json:"upstream_repo_id"`
	Owner        string            `json:"owner"`
	Revision     string            `json:"revision"`
	LeaseSeconds int64             `json:"lease_seconds"`
	RenewBefore  int64             `json:"renew_before_seconds"`
	NotAfter     time.Time         `json:"not_after,omitempty"`
	InviterIDs   []int64           `json:"inviter_user_ids,omitempty"`
	Paused       []string          `json:"paused,omitempty"`
	Resume       map[string]uint64 `json:"resume_generation,omitempty"`
}

func (p DiscoveryPolicy) valid() bool {
	if !repositoryName(p.Upstream) || p.UpstreamID <= 0 || strings.TrimSpace(p.Owner) == "" || !slug.MatchString(p.Revision) ||
		p.LeaseSeconds <= 0 || p.LeaseSeconds > int64((1<<63-1)/time.Second) || p.RenewBefore <= 0 || p.RenewBefore >= p.LeaseSeconds {
		return false
	}
	ids := map[int64]bool{}
	for _, id := range p.InviterIDs {
		if id <= 0 || ids[id] {
			return false
		}
		ids[id] = true
	}
	for _, id := range p.Paused {
		if !ghsa.MatchString(id) {
			return false
		}
	}
	for id, n := range p.Resume {
		if !ghsa.MatchString(id) || n == 0 {
			return false
		}
	}
	return true
}
func (p DiscoveryPolicy) hash() string {
	// An exception for one advisory should not rotate other grants.
	p.Paused = nil
	p.Resume = nil
	b, _ := json.Marshal(p)
	h := sha256.Sum256(b)
	return hex.EncodeToString(h[:])
}
func (p DiscoveryPolicy) deadline(now time.Time) time.Time {
	end := now.Add(time.Duration(p.LeaseSeconds) * time.Second)
	if !p.NotAfter.IsZero() && end.After(p.NotAfter) {
		return p.NotAfter
	}
	return end
}
func (cfg Config) discoveryPolicy(id int64, now time.Time) (DiscoveryPolicy, bool) {
	for _, p := range cfg.Discovery {
		if p.UpstreamID == id && (p.NotAfter.IsZero() || now.Before(p.NotAfter)) {
			return p, true
		}
	}
	return DiscoveryPolicy{}, false
}

type PullSummary struct {
	Number    int       `json:"number"`
	State     string    `json:"state"`
	Base      string    `json:"base"`
	Head      string    `json:"head_sha"`
	UpdatedAt time.Time `json:"updated_at"`
	ForkHead  bool      `json:"fork_head,omitempty"`
}

type Observation struct {
	UpstreamID       int64         `json:"upstream_repo_id"`
	GHSA             string        `json:"ghsa"`
	Fork             *Repository   `json:"fork,omitempty"`
	Pulls            []PullSummary `json:"pulls,omitempty"`
	ObservedAt       time.Time     `json:"observed_at"`
	Status           string        `json:"status"`
	OperationID      string        `json:"operation_id,omitempty"`
	Suppressed       string        `json:"suppressed,omitempty"`
	ResumeGeneration uint64        `json:"resume_generation,omitempty"`
	MissingSince     time.Time     `json:"missing_since,omitempty"`
}

func (o Observation) scope() string {
	return Registration{UpstreamID: o.UpstreamID, GHSA: o.GHSA}.Scope()
}

// Lease belongs to one immutable registration. ExpiresAt on Registration is
// the original grant deadline and remains covered by its legacy fingerprint.
type Lease struct {
	RemovalAttempted bool          `json:"removal_attempted,omitempty"`
	AdminID          int64         `json:"admin_user_id"`
	Owner            string        `json:"policy_owner"`
	Revision         string        `json:"policy_revision"`
	PolicyHash       string        `json:"policy_hash"`
	ExpiresAt        time.Time     `json:"lease_expires_at"`
	RenewedAt        time.Time     `json:"renewed_at,omitempty"`
	EndReason        string        `json:"end_reason,omitempty"`
	ArchivedPulls    []PullSummary `json:"archived_pulls,omitempty"`
}

func (r *Record) deadline() time.Time {
	if r.Lease != nil {
		return r.Lease.ExpiresAt
	}
	return r.Registration.ExpiresAt
}

// ResolveSource joins a fresh policy and a single atomic ledger snapshot.
// A removed policy denies issuance even before the worker observes the change.
func (l Ledger) ResolveSource(cfg Config, repo string, now time.Time) (Registration, bool) {
	var reg Registration
	count := 0
	manual := map[string]bool{}
	for _, r := range cfg.Registrations {
		manual[r.Scope()] = true
		if strings.EqualFold(r.Fork, repo) {
			if !now.Before(r.ExpiresAt) {
				return Registration{}, false
			}
			reg = r
			count++
		}
	}
	for scope, o := range l.Catalog {
		rec := l.Records[o.OperationID]
		if rec == nil || rec.Lease == nil || !strings.EqualFold(rec.Registration.Fork, repo) || rec.State == Revoked {
			continue
		}
		r := rec.Registration
		p, ok := cfg.discoveryPolicy(o.UpstreamID, now)
		if !ok || manual[scope] || o.Fork == nil || o.Fork.ID != r.ForkID || o.Fork.FullName != r.Fork || !o.Fork.Private || o.Suppressed != "" || o.Status != "active" || rec.Lease.EndReason != "" ||
			rec.Lease.AdminID != cfg.AdminID || p.Upstream != r.Upstream || p.hash() != rec.Lease.PolicyHash ||
			!now.Before(rec.deadline()) || p.paused(o.GHSA) {
			return Registration{}, false
		}
		reg = r
		count++
	}
	rec := l.Records[reg.OperationID]
	return reg, count == 1 && rec != nil && reg.Enabled && now.Before(rec.deadline()) && !reg.ApprovedAt.After(now.Add(30*time.Second)) && (rec.Lease == nil || !manual[reg.Scope()])
}
func (p DiscoveryPolicy) paused(id string) bool {
	for _, v := range p.Paused {
		if v == id {
			return true
		}
	}
	return false
}
