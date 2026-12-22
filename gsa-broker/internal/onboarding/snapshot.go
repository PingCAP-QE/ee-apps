package onboarding

import (
	"crypto/sha256"
	"encoding/hex"
	"sort"
	"time"
)

// Snapshot is a value projection, never a JSON view of the ledger. Only the
// single controller goroutine builds it, between reconciliation rounds.
type Snapshot struct {
	CapturedAt time.Time    `json:"capturedAt"`
	Incomplete bool         `json:"incomplete"`
	Policies   []PolicyView `json:"policies"`
	Items      []Item       `json:"items"`
}
type PolicyView struct {
	Upstream     string    `json:"upstream"`
	Revision     string    `json:"revision,omitempty"`
	LeaseSeconds int64     `json:"leaseSeconds,omitempty"`
	RenewBefore  int64     `json:"renewBefore,omitempty"`
	NotAfter     time.Time `json:"notAfter,omitzero"`
	Fixed        int       `json:"fixed"`
}
type Item struct {
	ID         string     `json:"id"`
	Advisory   string     `json:"advisory"`
	Upstream   string     `json:"upstream"`
	Source     string     `json:"source"`
	Status     string     `json:"status"`
	Paused     bool       `json:"paused"`
	Fork       string     `json:"fork,omitempty"`
	ObservedAt time.Time  `json:"observedAt,omitzero"`
	Pulls      []PullView `json:"pulls,omitempty"`
	Operation  *Progress  `json:"operation,omitempty"`
}
type PullView struct {
	Number int    `json:"number"`
	State  string `json:"state"`
}
type Progress struct {
	ID             string     `json:"id"`
	State          State      `json:"state"`
	Reason         string     `json:"reason,omitempty"`
	VerifiedAt     time.Time  `json:"verifiedAt,omitzero"`
	RetryAt        time.Time  `json:"retryAt,omitzero"`
	FixedUntil     *time.Time `json:"fixedUntil,omitempty"`
	LeaseUntil     *time.Time `json:"leaseUntil,omitempty"`
	RenewedAt      time.Time  `json:"renewedAt,omitzero"`
	Revision       string     `json:"revision,omitempty"`
	CleanupPending bool       `json:"cleanupPending"`
}

func opaque(key string) string {
	sum := sha256.Sum256([]byte(key))
	return hex.EncodeToString(sum[:16])
}

// Ledger reasons may contain adapter errors. Only expose reviewed codes.
func safeCode(s string) string {
	switch s {
	case "", "registered", "granting", "awaiting_acceptance", "access_ready", "revoked", "blocked", "paused", "waiting_fork", "waiting_pr", "active", "discovered", "suspected_missing", "fork_replaced", "fork_removed", "fork_identity_mismatch", "identity_mismatch", "invalid_fork", "blocked_discovery_access", "invalid_pr_list", "cleanup_pending", "cleanup_blocked", "manual_history", "onboarding", "backoff", "access_unavailable", "advisory_unavailable", "discovery_unavailable", "identity_unavailable", "expired", "policy_changed", "policy_disabled", "collaborator_removed", "published", "withdrawn", "closed", "registration_removed", "registration_withdrawn_or_expired", "approval_expired", "approval_in_future", "source_access_lost", "membership_conflict", "immutable_operation_changed", "bot_identity_mismatch", "grant_outcome_unconfirmed", "grant_membership_unconfirmed", "ambiguous_invitations":
		return s
	default:
		return "unavailable"
	}
}

func progress(r *Record) *Progress {
	if r == nil {
		return nil
	}
	end := r.deadline()
	p := &Progress{ID: opaque("operation/" + r.Registration.Scope() + "/" + r.Registration.OperationID), State: r.State, Reason: safeCode(r.Reason), VerifiedAt: r.VerifiedAt, RetryAt: r.RetryAt, CleanupPending: r.ManagedGrant && r.State == Revoked}
	if l := r.Lease; l != nil {
		p.LeaseUntil = &end
		p.RenewedAt = l.RenewedAt
		if slug.MatchString(l.Revision) {
			p.Revision = l.Revision
		}
		if l.EndReason != "" {
			p.CleanupPending = r.ManagedGrant
			if p.Reason == "" {
				p.Reason = safeCode(l.EndReason)
			}
		}
	} else {
		p.FixedUntil = &end
	}
	return p
}

// Project intersects the externally pinned pilot scope with current policy.
// It copies every field before publication. No HTTP reader touches Store.
func (s *Store) Project(cfg Config, upstream int64, now time.Time, incomplete bool) *Snapshot {
	view := &Snapshot{CapturedAt: now.UTC(), Incomplete: incomplete || now.Before(s.RetryAt), Items: []Item{}}
	var policy PolicyView
	var discovery DiscoveryPolicy
	for _, p := range cfg.Discovery {
		if p.UpstreamID != upstream {
			continue
		}
		discovery = p
		policy = PolicyView{Upstream: p.Upstream, Revision: p.Revision, LeaseSeconds: p.LeaseSeconds, RenewBefore: p.RenewBefore, NotAfter: p.NotAfter}
	}
	// A previous manual operation or automatic lease can block its
	// replacement while GitHub cleanup is outstanding.
	pending := map[string]*Record{}
	for _, rec := range s.Records {
		if rec.Registration.UpstreamID == upstream && rec.ManagedGrant && (rec.State == Revoked || rec.Lease != nil && rec.Lease.EndReason != "") {
			pending[rec.Registration.Scope()] = rec
		}
	}
	fixed := map[string]bool{}
	for _, r := range cfg.Registrations {
		if r.UpstreamID != upstream {
			continue
		}
		fixed[r.Scope()] = true
		policy.Upstream = r.Upstream
		policy.Fixed++
		a := Item{ID: opaque(r.Scope()), Advisory: r.GHSA, Upstream: r.Upstream, Source: "fixed", Status: "pending", Fork: r.Fork}
		if rec := s.Records[r.OperationID]; rec != nil && rec.Registration.Scope() == r.Scope() && rec.Lease == nil {
			a.Operation = progress(rec)
			a.Status = string(rec.State)
			if rec.State == AccessReady {
				switch {
				case now.Before(rec.RetryAt):
					a.Status = "backoff"
				case rec.Reason != "" || rec.VerifiedAt.IsZero():
					a.Status = "access_unavailable"
				}
			}
		}
		if !r.Enabled {
			a.Status = "disabled"
		}
		if prior := pending[r.Scope()]; prior != nil {
			a.Operation = progress(prior)
			a.Status = "cleanup_pending"
		}
		view.Items = append(view.Items, a)
	}
	if policy.Upstream == "" {
		return nil
	}
	view.Policies = []PolicyView{policy}
	for key, o := range s.Catalog {
		if o.UpstreamID != upstream || fixed[key] || discovery.UpstreamID == 0 {
			continue
		}
		a := Item{ID: opaque(key), Advisory: o.GHSA, Upstream: discovery.Upstream, Source: "discovery", Status: safeCode(o.Status), ObservedAt: o.ObservedAt, Paused: o.Suppressed == "paused" || discovery.paused(o.GHSA)}
		if o.Fork != nil && repositoryName(o.Fork.FullName) {
			a.Fork = o.Fork.FullName
		}
		for _, pr := range o.Pulls {
			if pr.Number > 0 && (pr.State == "open" || pr.State == "closed") {
				a.Pulls = append(a.Pulls, PullView{pr.Number, pr.State})
			}
		}
		if rec := s.Records[o.OperationID]; rec != nil && rec.Registration.Scope() == key && rec.Lease != nil {
			a.Operation = progress(rec)
		}
		view.Items = append(view.Items, a)
	}
	sort.Slice(view.Items, func(i, j int) bool { return view.Items[i].ID < view.Items[j].ID })
	return view
}
