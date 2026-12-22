package onboarding

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"sort"
	"strings"
	"time"
)

type discoveryClient interface {
	Drafts(context.Context, string) ([]Advisory, error)
	Pulls(context.Context, string) ([]Pull, error)
}

// The same worker owns the catalog, renewal, revocation and collaborator
// mutations. A catalog entry without a verified operation grants no access.
func (c *Controller) discover(ctx context.Context) error {
	s := c.Store
	if len(c.Config.Discovery) == 0 && s.Catalog == nil {
		return nil
	}
	if s.Catalog == nil {
		s.Version = 2
		s.Catalog = map[string]*Observation{}
	}
	manual := map[string]bool{}
	for _, r := range c.Config.Registrations {
		manual[r.Scope()] = true
	}
	now := c.Now().UTC()
	var first error
	remember := func(err error) {
		if first == nil {
			first = err
		}
		var api *APIError
		if errors.As(err, &api) && api.RetryAt.After(s.RetryAt) {
			s.RetryAt = api.RetryAt
		}
	}
	// End leases before discovery, even if the next listing is unavailable.
	for key, o := range s.Catalog {
		p, enabled := c.Config.discoveryPolicy(o.UpstreamID, now)
		rec := s.Records[o.OperationID]
		if p.paused(o.GHSA) {
			o.Suppressed = "paused"
			o.ResumeGeneration = max(o.ResumeGeneration, p.Resume[o.GHSA])
		}
		if rec == nil {
			continue
		}
		reason := rec.Lease.EndReason
		switch {
		case reason != "":
		case rec.State == Revoked:
			reason = rec.Reason
			if reason == "" {
				reason = "revoked"
			}
			if reason == "collaborator_removed" {
				o.Suppressed = reason
			}
		case o.Suppressed != "":
			reason = o.Suppressed
		case !enabled || manual[key]:
			reason = "policy_disabled"
		case !now.Before(rec.deadline()):
			reason = "expired"
		case rec.Lease.PolicyHash != p.hash():
			reason = "policy_changed"
		}
		if reason != "" && (rec.State != Revoked || rec.ManagedGrant || rec.Lease.EndReason == "") {
			if err := c.end(ctx, o, reason); err != nil {
				if errors.Is(err, ErrLedgerPersistence) {
					return err
				}
				remember(err)
			}
		}
	}
	if now.Before(s.RetryAt) {
		return errors.Join(first, s.Save())
	}
	s.RetryAt = time.Time{}
	client, ok := c.Admin.(discoveryClient)
	if !ok && len(c.Config.Discovery) > 0 {
		return errors.New("missing_discovery_client")
	}
	for _, p := range c.Config.Discovery {
		if _, enabled := c.Config.discoveryPolicy(p.UpstreamID, c.Now()); !enabled {
			continue
		}
		if ctx.Err() != nil || c.Now().Before(s.RetryAt) {
			break
		}
		if err := c.scan(ctx, client, p, manual); err != nil {
			if errors.Is(err, ErrLedgerPersistence) {
				return err
			}
			remember(err)
		}
	}
	return errors.Join(first, s.Save())
}

func (c *Controller) scan(ctx context.Context, client discoveryClient, p DiscoveryPolicy, manual map[string]bool) error {
	s := c.Store
	// Always revisit known objects even if missing from a successful draft list.
	// If listing fails, individual reads can retire terminal objects but never
	// authorize or renew based on a partial scan.
	actor, err := c.Admin.Identity(ctx)
	if err == nil && actor.ID != c.Config.AdminID {
		err = errors.New("admin_identity_mismatch")
	}
	if err == nil {
		var repo Repository
		repo, err = c.Admin.Repo(ctx, p.Upstream)
		if err == nil && (repo.ID != p.UpstreamID || repo.FullName != p.Upstream) {
			err = errors.New("upstream_identity_mismatch")
		}
	}
	if err != nil {
		for _, o := range s.Catalog {
			if o.UpstreamID == p.UpstreamID && o.Suppressed == "" {
				o.Status = "identity_unavailable"
			}
		}
		return err
	}
	drafts, listErr := client.Drafts(ctx, p.Upstream)
	if listErr == nil {
		for _, a := range drafts {
			if !ghsa.MatchString(a.GHSA) || a.State != "draft" {
				listErr = errors.New("invalid_draft_list")
				break
			}
			o := &Observation{UpstreamID: p.UpstreamID, GHSA: a.GHSA, Status: "discovered", ResumeGeneration: p.Resume[a.GHSA]}
			if s.Catalog[o.scope()] == nil {
				s.Catalog[o.scope()] = o
			}
		}
	}
	var todo []*Observation
	for key, o := range s.Catalog {
		if o.UpstreamID != p.UpstreamID || manual[key] {
			continue
		}
		rec := s.Records[o.OperationID]
		if rec != nil && rec.Lease.EndReason != "" && (rec.ManagedGrant || rec.State != Revoked) {
			continue
		}
		if p.paused(o.GHSA) {
			o.Status = "paused"
			o.Suppressed = "paused"
			o.ResumeGeneration = max(o.ResumeGeneration, p.Resume[o.GHSA])
			continue
		}
		if o.Suppressed != "" && p.Resume[o.GHSA] <= o.ResumeGeneration {
			continue
		}
		if p.Resume[o.GHSA] > o.ResumeGeneration {
			o.Suppressed = ""
			o.ResumeGeneration = max(o.ResumeGeneration, p.Resume[o.GHSA])
		}
		if listErr != nil {
			o.Status = "discovery_unavailable"
		}
		todo = append(todo, o)
	}
	sort.Slice(todo, func(i, j int) bool { return todo[i].GHSA < todo[j].GHSA })
	var api *APIError
	if errors.As(listErr, &api) && api.RetryAt.After(c.Now()) {
		return listErr
	}
	first := listErr
	for _, o := range todo {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		err := c.observe(ctx, client, p, o, listErr == nil)
		if errors.Is(err, ErrLedgerPersistence) {
			return err
		}
		// Publish negative decisions before contacting any other upstream.
		if o.Status != "active" {
			if saveErr := s.Save(); saveErr != nil {
				return saveErr
			}
		}
		if err != nil {
			if errors.As(err, &api) && api.RetryAt.After(c.Now()) {
				return err
			}
			if first == nil {
				first = err
			}
		}
	}
	return first
}

func (c *Controller) observe(ctx context.Context, client discoveryClient, p DiscoveryPolicy, o *Observation, complete bool) error {
	now := c.Now().UTC()
	s := c.Store
	rec := s.Records[o.OperationID]
	live := rec != nil && rec.Lease.EndReason == ""
	r := Registration{Upstream: p.Upstream, UpstreamID: p.UpstreamID, GHSA: o.GHSA}
	a, err := c.Admin.Advisory(ctx, r)
	if err != nil || a.GHSA != o.GHSA {
		o.Status = "advisory_unavailable"
		return errors.Join(err, errors.New("advisory_unavailable"))
	}
	o.ObservedAt = now
	if a.State == "published" || a.State == "closed" {
		o.Suppressed = a.State
		return c.end(ctx, o, a.State)
	}
	if a.State != "draft" || !complete || a.Users == nil {
		o.Status = "discovery_unavailable"
		return errors.New("discovery_unavailable")
	}
	if live && !hasBot(a, rec.BotID) && (rec.State == AccessReady || rec.State == AwaitingAcceptance) {
		rec.ManagedGrant = false
		o.Suppressed = "collaborator_removed"
		return c.end(ctx, o, o.Suppressed)
	}
	if a.Fork == nil {
		if !live && o.Fork == nil {
			o.Status = "waiting_fork"
			return nil
		}
		o.Status = "suspected_missing"
		// A 404 can just mean lost access. Require repeated authoritative loss of
		// the binding plus an independent negative lookup of the previous fork.
		if o.MissingSince.IsZero() {
			o.MissingSince = now
			return nil
		}
		if !live && rec != nil && rec.Lease.EndReason == "fork_removed" {
			o.Status = "fork_removed"
			return nil
		}
		if o.Fork == nil || !now.After(o.MissingSince) {
			return nil
		}
		_, err = c.Admin.Repo(ctx, o.Fork.FullName)
		var api *APIError
		if errors.As(err, &api) && api.Status == 404 {
			if !live {
				o.Status = "fork_removed"
				return nil
			}
			return c.end(ctx, o, "fork_removed")
		}
		return err
	}
	o.MissingSince = time.Time{}
	f := *a.Fork
	if !repositoryName(f.FullName) || !f.Private || f.ID <= 0 || f.ID == p.UpstreamID || strings.EqualFold(f.FullName, p.Upstream) {
		o.Status = "invalid_fork"
		return errors.New("invalid_fork")
	}
	if live && f.ID != rec.Registration.ForkID {
		return c.end(ctx, o, "fork_replaced")
	}
	if live && f.FullName != rec.Registration.Fork {
		o.Status = "fork_identity_mismatch"
		return errors.New("fork_identity_mismatch")
	}
	if o.Fork != nil && o.Fork.ID != f.ID {
		o.Pulls = nil
	}
	o.Fork = &f
	repo, err := c.Admin.Repo(ctx, f.FullName)
	if err != nil || repo != f {
		o.Status = "blocked_discovery_access"
		return errors.Join(err, errors.New("fork_unavailable"))
	}
	pulls, err := client.Pulls(ctx, f.FullName)
	if err != nil {
		o.Status = "blocked_discovery_access"
		return err
	}
	summary, open, err := summarize(pulls, p.UpstreamID, f)
	if err != nil {
		o.Status = "invalid_pr_list"
		return err
	}
	o.Pulls = summary
	if !live {
		return c.start(ctx, p, o, open)
	}
	return c.refresh(ctx, p, o, rec)
}

func (c *Controller) start(ctx context.Context, p DiscoveryPolicy, o *Observation, open bool) error {
	s := c.Store
	r := Registration{Upstream: p.Upstream, UpstreamID: p.UpstreamID, GHSA: o.GHSA}
	f := o.Fork
	if !open {
		o.Status = "waiting_pr"
		return nil
	}
	// Never adopt or revive a manual approval by scanning. An explicit
	// per-advisory recovery permits a fresh generation after withdrawal.
	for _, previous := range s.Records {
		if previous.Registration.Scope() != o.scope() {
			continue
		}
		if previous.ManagedGrant || previous.State != Revoked {
			o.Status = "cleanup_pending"
			return nil
		}
		if previous.Lease == nil && p.Resume[o.GHSA] == 0 {
			o.Status = "manual_history"
			return nil
		}
	}
	now := c.Now().UTC()
	r.ApprovedAt = now
	r.ExpiresAt = p.deadline(now)
	r.ApprovedBy = "gsa-broker"
	r.Enabled = true
	r.Fork = f.FullName
	r.ForkID = f.ID
	r.InviterIDs = p.InviterIDs
	if len(r.InviterIDs) == 0 {
		r.InviterIDs = []int64{c.Config.AdminID}
	}
	var nonce [16]byte
	if _, err := rand.Read(nonce[:]); err != nil {
		return err
	}
	r.OperationID = "auto-" + hex.EncodeToString(nonce[:])
	if err := r.validate(); err != nil {
		return err
	}
	rec := &Record{Registration: r, Fingerprint: r.Fingerprint(), BotID: c.Config.BotID, State: Registered,
		Lease:  &Lease{AdminID: c.Config.AdminID, Owner: p.Owner, Revision: p.Revision, PolicyHash: p.hash(), ExpiresAt: r.ExpiresAt},
		Events: []Event{{At: now, Action: "automatic_registration"}}}
	s.Records[r.OperationID] = rec
	o.OperationID = r.OperationID
	o.Status = "onboarding"
	if err := s.Save(); err != nil {
		return err
	}
	return c.refresh(ctx, p, o, rec)
}

func (c *Controller) refresh(ctx context.Context, p DiscoveryPolicy, o *Observation, rec *Record) error {
	if rec.Lease.AdminID != c.Config.AdminID || rec.BotID != c.Config.BotID {
		o.Status = "identity_mismatch"
		return errors.New("identity_mismatch")
	}
	if c.Now().Before(rec.RetryAt) {
		o.Status = "backoff"
		return nil
	}
	if err := c.reconcile(ctx, rec.Registration); err != nil {
		o.Status = "access_unavailable"
		return err
	}
	if rec.State == Revoked {
		if rec.Reason == "collaborator_removed" {
			o.Suppressed = rec.Reason
		}
		return c.end(ctx, o, rec.Reason)
	}
	if rec.State != AccessReady || rec.Reason != "" {
		o.Status = string(rec.State)
		return nil
	}
	now := c.Now().UTC()
	if !now.Before(rec.deadline()) {
		return c.end(ctx, o, "expired")
	}
	o.Status = "active"
	if rec.deadline().Sub(now) <= time.Duration(p.RenewBefore)*time.Second && p.deadline(now).After(rec.deadline()) {
		rec.Lease.ExpiresAt = p.deadline(now)
		rec.Lease.RenewedAt = now
		rec.Events = append(rec.Events, Event{At: now, Action: "lease_renewed"})
	}
	return c.Store.Save()
}

// HasBoundBase permits GitHub's upstream base on advisory PRs and the
// existing fork-local form. Both IDs come from the verified advisory scope.
func (pr Pull) HasBoundBase(upstreamID, forkID int64) bool {
	base := pr.Base.Repo
	return base != nil && base.ID > 0 && (base.ID == upstreamID || base.ID == forkID)
}

func summarize(pulls []Pull, upstreamID int64, f Repository) ([]PullSummary, bool, error) {
	var result []PullSummary
	seen := map[int]bool{}
	open := false
	for _, pr := range pulls {
		sha, err := hex.DecodeString(pr.Head.SHA)
		if err != nil || len(sha) != 20 || pr.Number <= 0 || pr.Base.Ref == "" || !pr.HasBoundBase(upstreamID, f.ID) ||
			(pr.State != "open" && pr.State != "closed") {
			return nil, false, errors.New("invalid_pr")
		}
		if seen[pr.Number] {
			continue
		}
		seen[pr.Number] = true
		// Match the fixed-SHA build path: only a private-fork head may trigger
		// initial access. Closed PRs may have lost their source repository.
		forkHead := pr.Head.Repo != nil && pr.Head.Repo.ID == f.ID
		open = open || (pr.State == "open" && forkHead)
		result = append(result, PullSummary{
			Number: pr.Number, State: pr.State, Base: pr.Base.Ref, Head: pr.Head.SHA, UpdatedAt: pr.UpdatedAt, ForkHead: forkHead,
		})
	}
	return result, open, nil
}

// Local termination is durable before any remote cleanup. An uncertain PATCH
// keeps ownership and prevents replacing the operation until confirmed.
func (c *Controller) end(ctx context.Context, o *Observation, reason string) error {
	o.Status = reason
	rec := c.Store.Records[o.OperationID]
	if rec == nil {
		return c.Store.Save()
	}
	if rec.Lease.EndReason == "" {
		rec.Lease.EndReason = reason
		rec.Lease.ArchivedPulls = o.Pulls
		rec.Events = append(rec.Events, Event{At: c.Now().UTC(), Action: "lease_ended:" + reason})
	}
	if rec.ManagedGrant {
		o.Status = "cleanup_pending"
	}
	if err := c.Store.Save(); err != nil {
		return err
	}
	if err := c.withdraw(ctx, rec, rec.Lease.EndReason); err != nil {
		o.Status = "cleanup_blocked"
		return err
	}
	if !rec.ManagedGrant {
		o.Status = reason
		if o.Suppressed != "" {
			o.Status = o.Suppressed
		}
	}
	return c.Store.Save()
}
