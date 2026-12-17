package onboarding

import (
	"context"
	"errors"
	"sort"
	"time"
)

type GitHub interface {
	Identity(context.Context) (User, error)
	Repo(context.Context, string) (Repository, error)
	Advisory(context.Context, Registration) (Advisory, error)
	SetUsers(context.Context, Registration, []string) (Receipt, error)
	Invitations(context.Context) ([]Invitation, error)
	Accept(context.Context, int64) (Receipt, error)
	ProbeRefs(context.Context, string) error
}

type Controller struct {
	Config                      Config
	Store                       *Store
	Admin, Inviter, Source      GitHub
	Now                         func() time.Time
	sourceCredentialFingerprint string
}

func NewController(cfg Config, store *Store) (*Controller, error) {
	if err := cfg.Validate(); err != nil {
		return nil, err
	}
	seen := map[string]bool{}
	tokens := []string{}
	for _, path := range []string{cfg.AdminTokenFile, cfg.InvitationTokenFile, cfg.SourceTokenFile} {
		token, err := ReadToken(path)
		if err != nil {
			return nil, err
		}
		if seen[token] {
			return nil, errors.New("distinct_credentials_required")
		}
		seen[token] = true
		tokens = append(tokens, token)
	}
	return &Controller{Config: cfg, Store: store, Admin: NewClient(tokens[0]),
		Inviter: NewClient(tokens[1]), Source: NewClient(tokens[2]), Now: time.Now, sourceCredentialFingerprint: CredentialFingerprint(tokens[2])}, nil
}

// ReconcileAll processes withdrawals before new operations. Missing/disabled
// registrations and expiry invalidate readiness even across process restarts.
func (c *Controller) ReconcileAll(ctx context.Context) error {
	current := map[string]bool{}
	for _, r := range c.Config.Registrations {
		current[r.OperationID] = true
	}
	var first error
	pendingWithdrawals := map[string]bool{}
	for id, record := range c.Store.Records {
		if record.Lease != nil {
			if record.ManagedGrant || record.State != Revoked {
				pendingWithdrawals[record.Registration.Scope()] = true
			}
			continue
		}
		if !current[id] {
			if err := c.withdraw(ctx, record, "registration_removed"); err != nil {
				if errors.Is(err, ErrLedgerPersistence) {
					return err
				}
				if first == nil {
					first = err
				}
			}
			if record.ManagedGrant {
				pendingWithdrawals[record.Registration.Scope()] = true
			}
		}
	}
	for _, r := range c.Config.Registrations {
		if pendingWithdrawals[r.Scope()] {
			if first == nil {
				first = errors.New("prior_withdrawal_pending")
			}
			continue
		}
		if err := c.reconcile(ctx, r); err != nil {
			if errors.Is(err, ErrLedgerPersistence) {
				return err
			}
			if first == nil {
				first = err
			}
		}
	}
	return errors.Join(first, c.discover(ctx))
}

func (c *Controller) change(record *Record, state State, reason string) error {
	if record.State != state || record.Reason != reason {
		record.Events = append(record.Events, Event{At: c.Now().UTC(), Action: string(state) + ":" + reason})
	}
	record.State, record.Reason = state, reason
	if state != AccessReady || reason != "" {
		record.VerifiedAt = time.Time{}
		record.SourceCredentialFingerprint = ""
	}
	return c.Store.Save()
}

func (c *Controller) failure(record *Record, err error) error {
	record.Reason = err.Error() // Adapter errors are fixed codes, never response bodies/tokens.
	record.VerifiedAt = time.Time{}
	record.SourceCredentialFingerprint = ""
	var api *APIError
	if errors.As(err, &api) && !api.RetryAt.IsZero() {
		record.RetryAt = api.RetryAt
	}
	if saveErr := c.Store.Save(); saveErr != nil {
		return saveErr
	}
	return err
}

func (c *Controller) adminSnapshot(ctx context.Context, r Registration) (Advisory, error) {
	a, err := c.advisorySnapshot(ctx, r)
	if err != nil {
		return Advisory{}, err
	}
	if !matchesDraft(a, r) {
		return Advisory{}, errors.New("advisory_scope_unavailable")
	}
	return a, nil
}

func matchesDraft(a Advisory, r Registration) bool {
	return a.State == "draft" && a.Fork != nil && a.Fork.ID == r.ForkID && a.Fork.FullName == r.Fork && a.Fork.Private
}

// Withdrawal still needs verified identities and the complete collaborator set
// when publication or deletion has already removed the original fork.
func (c *Controller) advisorySnapshot(ctx context.Context, r Registration) (Advisory, error) {
	u, err := c.Admin.Identity(ctx)
	if err != nil {
		return Advisory{}, err
	}
	if u.ID != c.Config.AdminID {
		return Advisory{}, errors.New("admin_identity_mismatch")
	}
	upstream, err := c.Admin.Repo(ctx, r.Upstream)
	if err != nil {
		return Advisory{}, err
	}
	if upstream.ID != r.UpstreamID || upstream.FullName != r.Upstream {
		return Advisory{}, errors.New("upstream_identity_mismatch")
	}
	a, err := c.Admin.Advisory(ctx, r)
	if err != nil {
		return a, err
	}
	if a.GHSA != r.GHSA || a.Users == nil {
		return a, errors.New("advisory_scope_unavailable")
	}
	ids := map[int64]bool{}
	for _, user := range a.Users {
		if user.ID <= 0 || !slug.MatchString(user.Login) || ids[user.ID] {
			return a, errors.New("invalid_collaborator_set")
		}
		ids[user.ID] = true
	}
	return a, nil
}

func hasBot(a Advisory, id int64) bool {
	for _, u := range a.Users {
		if u.ID == id {
			return true
		}
	}
	return false
}

func userNames(a Advisory, bot User, present bool) []string {
	names := []string{}
	for _, u := range a.Users {
		if u.ID != bot.ID {
			names = append(names, u.Login)
		}
	}
	if present {
		names = append(names, bot.Login)
	}
	sort.Strings(names)
	return names
}

func sameOthers(before, after Advisory, botID int64) bool {
	ids := map[int64]bool{}
	for _, u := range after.Users {
		ids[u.ID] = true
	}
	for _, u := range before.Users {
		if u.ID != botID && !ids[u.ID] {
			return false
		}
	}
	teams := map[int64]bool{}
	for _, team := range after.Teams {
		teams[team.ID] = true
	}
	for _, team := range before.Teams {
		if !teams[team.ID] {
			return false
		}
	}
	return true
}

func (c *Controller) reconcile(ctx context.Context, r Registration) error {
	record, exists := c.Store.Records[r.OperationID]
	if !exists {
		record = &Record{Registration: r, Fingerprint: r.Fingerprint(), BotID: c.Config.BotID, State: Registered}
		c.Store.Records[r.OperationID] = record
		if err := c.Store.Save(); err != nil {
			return err
		}
	}
	if record.Fingerprint != r.Fingerprint() || record.BotID != c.Config.BotID {
		return c.change(record, Blocked, "immutable_operation_changed")
	}
	if !r.Enabled || !c.Now().Before(record.deadline()) {
		return c.withdraw(ctx, record, "registration_withdrawn_or_expired")
	}
	if r.ApprovedAt.After(c.Now().Add(30 * time.Second)) {
		return c.change(record, Blocked, "approval_in_future")
	}
	if record.State == Revoked {
		return c.withdraw(ctx, record, record.Reason)
	}
	if record.State == Blocked {
		return nil
	}
	if c.Now().Before(record.RetryAt) {
		return nil
	}
	record.RetryAt = time.Time{}
	a, err := c.advisorySnapshot(ctx, r)
	if err != nil {
		return c.failure(record, err)
	}
	if a.State == "published" || a.State == "closed" {
		if record.Lease != nil {
			c.Store.Catalog[r.Scope()].Suppressed = a.State
		}
		return c.withdraw(ctx, record, a.State)
	}
	if !matchesDraft(a, r) {
		return c.failure(record, errors.New("advisory_scope_unavailable"))
	}
	inviteUser, err := c.Inviter.Identity(ctx)
	if err != nil {
		return c.failure(record, err)
	}
	sourceUser, err := c.Source.Identity(ctx)
	if err != nil {
		return c.failure(record, err)
	}
	if inviteUser.ID != c.Config.BotID || sourceUser.ID != c.Config.BotID || !slug.MatchString(sourceUser.Login) {
		return c.change(record, Blocked, "bot_identity_mismatch")
	}
	member := hasBot(a, c.Config.BotID)
	if !member && (record.State == AwaitingAcceptance || record.State == AccessReady) {
		record.ManagedGrant = false // the observed grant is gone; do not own a later external grant
		return c.change(record, Revoked, "collaborator_removed")
	}
	if record.State == Granting && !member {
		// A crash/timeout after submission cannot prove whether an operator
		// subsequently removed the grant. Never automatically re-add it.
		return c.change(record, Blocked, "grant_outcome_unconfirmed")
	}
	if record.State == Registered && !member {
		// Re-read immediately before a full-set update. Administrators must
		// coordinate membership editing; GitHub offers no compare-and-swap.
		fresh, err := c.adminSnapshot(ctx, r)
		if err != nil {
			return c.failure(record, err)
		}
		if hasBot(fresh, c.Config.BotID) {
			a, member = fresh, true
		} else {
			a = fresh
			if !c.Now().Before(record.deadline()) {
				return c.withdraw(ctx, record, "approval_expired")
			}
			record.GrantAttemptAt, record.ManagedGrant = c.Now().UTC(), true
			if err := c.change(record, Granting, ""); err != nil {
				return err
			}
			receipt, err := c.Admin.SetUsers(ctx, r, userNames(a, sourceUser, true))
			record.Events = append(record.Events, Event{At: c.Now().UTC(), Action: "grant_submitted", Status: receipt.Status, RequestID: receipt.RequestID})
			if err != nil {
				var api *APIError
				if errors.As(err, &api) && (api.Status == 429 || (api.Status == 403 && !api.RetryAt.IsZero())) {
					record.ManagedGrant = false
					if saveErr := c.change(record, Registered, ""); saveErr != nil {
						return saveErr
					}
				}
				return c.failure(record, err)
			}
			if err := c.change(record, AwaitingAcceptance, ""); err != nil {
				return err
			}
			after, err := c.adminSnapshot(ctx, r)
			if err != nil {
				return c.failure(record, err)
			}
			if !sameOthers(a, after, c.Config.BotID) {
				return c.change(record, Blocked, "membership_conflict")
			}
			if !hasBot(after, c.Config.BotID) {
				return c.change(record, Blocked, "grant_membership_unconfirmed")
			}
			a = after
		}
	}
	if record.State == Registered || record.State == Granting {
		if err := c.change(record, AwaitingAcceptance, ""); err != nil {
			return err
		}
	}
	// Readiness depends on the source credential, never the invitation or admin token.
	if err := c.probe(ctx, r); err == nil {
		record.VerifiedAt = c.Now().UTC()
		record.SourceCredentialFingerprint = c.sourceCredentialFingerprint
		return c.change(record, AccessReady, "")
	} else {
		var api *APIError
		if !errors.As(err, &api) || (api.Status != 403 && api.Status != 404) {
			return c.failure(record, err)
		}
		if record.State == AccessReady {
			if record.Lease != nil {
				return c.failure(record, err)
			}
			return c.change(record, Blocked, "source_access_lost")
		}
	}
	if err := c.change(record, AwaitingAcceptance, ""); err != nil {
		return err
	}
	invitations, err := c.Inviter.Invitations(ctx)
	if err != nil {
		return c.failure(record, err)
	}
	matches := []Invitation{}
	for _, invitation := range invitations {
		if MatchesInvitation(invitation, r, c.Config.BotID, c.Now()) {
			matches = append(matches, invitation)
		}
	}
	if len(matches) > 1 {
		return c.change(record, Blocked, "ambiguous_invitations")
	}
	if len(matches) == 0 {
		return nil
	}
	// Persist the expected invitation before accepting. Retry starts with probe,
	// so a lost 204 response is reconciled by actual access, not guessed success.
	record.InvitationID = matches[0].ID
	if err := c.Store.Save(); err != nil {
		return err
	}
	fresh, err := c.adminSnapshot(ctx, r)
	if err != nil {
		return c.failure(record, err)
	}
	if !hasBot(fresh, c.Config.BotID) {
		record.ManagedGrant = false
		return c.change(record, Revoked, "collaborator_removed")
	}
	if !c.Now().Before(record.deadline()) {
		return c.withdraw(ctx, record, "approval_expired")
	}
	receipt, err := c.Inviter.Accept(ctx, matches[0].ID)
	record.Events = append(record.Events, Event{At: c.Now().UTC(), Action: "invitation_accept_submitted", Status: receipt.Status, RequestID: receipt.RequestID})
	if err != nil {
		return c.failure(record, err)
	}
	return c.Store.Save() // next reconcile verifies actual source access
}

func MatchesInvitation(i Invitation, r Registration, botID int64, now time.Time) bool {
	allowed := false
	for _, id := range r.InviterIDs {
		if id == i.Inviter.ID {
			allowed = true
		}
	}
	return i.ID > 0 && i.Invitee.ID == botID && allowed && i.Repository.ID == r.ForkID &&
		i.Repository.FullName == r.Fork && i.Repository.Private && i.Permissions == "write" && !i.Expired &&
		!i.CreatedAt.Before(r.ApprovedAt) && !i.CreatedAt.After(now.Add(30*time.Second)) && now.Before(r.ExpiresAt)
}

func (c *Controller) probe(ctx context.Context, r Registration) error {
	a, err := c.Source.Advisory(ctx, r)
	if err != nil {
		return err
	}
	if a.GHSA != r.GHSA || !matchesDraft(a, r) || !hasBot(a, c.Config.BotID) {
		return errors.New("source_advisory_mismatch")
	}
	fork, err := c.Source.Repo(ctx, r.Fork)
	if err != nil {
		return err
	}
	if fork.ID != r.ForkID || fork.FullName != r.Fork || !fork.Private {
		return errors.New("source_fork_mismatch")
	}
	return c.Source.ProbeRefs(ctx, r.Fork)
}

func (c *Controller) withdraw(ctx context.Context, record *Record, reason string) error {
	if record.State == Revoked && !record.ManagedGrant {
		return nil
	}
	if record.BotID != c.Config.BotID || (record.Lease != nil && record.Lease.AdminID != c.Config.AdminID) {
		return errors.New("withdrawal_identity_mismatch")
	}
	if err := c.change(record, Revoked, reason); err != nil {
		return err
	}
	if !record.ManagedGrant {
		return nil
	} // do not remove somebody else's pre-existing grant
	if c.Now().Before(record.RetryAt) {
		return nil
	}
	a, err := c.advisorySnapshot(ctx, record.Registration)
	if err != nil {
		return c.failure(record, err)
	}
	if !hasBot(a, record.BotID) {
		// An operator can remove us just before expiry or a policy change.
		// Never turn that observation into an immediate fresh grant.
		if record.Lease != nil && !record.Lease.RemovalAttempted {
			o := c.Store.Catalog[record.Registration.Scope()]
			if o.Suppressed == "" {
				o.Suppressed = "collaborator_removed"
			}
		}
		record.ManagedGrant = false
		return c.Store.Save()
	}
	if record.Lease != nil && !record.Lease.RemovalAttempted {
		record.Lease.RemovalAttempted = true
		if err := c.Store.Save(); err != nil {
			return err
		}
	}
	receipt, err := c.Admin.SetUsers(ctx, record.Registration, userNames(a, User{ID: record.BotID}, false))
	record.Events = append(record.Events, Event{At: c.Now().UTC(), Action: "revoke_submitted", Status: receipt.Status, RequestID: receipt.RequestID})
	if err != nil {
		return c.failure(record, err)
	}
	after, err := c.advisorySnapshot(ctx, record.Registration)
	if err != nil {
		return c.failure(record, err)
	}
	if hasBot(after, record.BotID) || !sameOthers(a, after, record.BotID) {
		return c.failure(record, errors.New("revocation_unconfirmed"))
	}
	record.ManagedGrant = false
	return c.Store.Save()
}
