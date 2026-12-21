// Package approval owns scheduled approval lifecycle work.
package approval

import (
	"context"
	"errors"
	"log"
	"time"

	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/store"
)

// Revoker withdraws already-issued dl shares. Phase 4 supplies the HTTP client;
// nil is valid while the share delivery path is not wired yet.
type Revoker interface {
	RevokeShare(ctx context.Context, shareID string) error
}

// ExpiryNotifier tells the requester that their request expired. nil disables
// the message; the sweep itself never depends on it.
type ExpiryNotifier interface {
	NotifyExpired(ctx context.Context, req *store.Request, hadLinks bool) error
}

// CardUpdater patches the approval cards of an expired request; nil disables it.
type CardUpdater interface {
	UpdateApprovalCards(ctx context.Context, req *store.Request, cards []store.ApprovalCard, outcome, actor, note string) error
}

type Sweeper struct {
	Store    store.Store
	Revoker  Revoker
	Cards    CardUpdater
	Notifier ExpiryNotifier
	Logger   *log.Logger
	Interval time.Duration
	Batch    int
}

func NewSweeper(st store.Store, revoker Revoker, logger *log.Logger) *Sweeper {
	if logger == nil {
		logger = log.Default()
	}
	return &Sweeper{Store: st, Revoker: revoker, Logger: logger, Interval: time.Minute, Batch: 100}
}

// Run performs an initial sweep and then repeats until ctx is cancelled.
func (s *Sweeper) Run(ctx context.Context) {
	s.sweep(ctx)
	s.RetryRevocations(ctx)
	ticker := time.NewTicker(s.interval())
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			s.sweep(ctx)
			s.RetryRevocations(ctx)
		}
	}
}

func (s *Sweeper) interval() time.Duration {
	if s.Interval <= 0 {
		return time.Minute
	}
	return s.Interval
}

func (s *Sweeper) batch() int {
	if s.Batch <= 0 {
		return 100
	}
	return s.Batch
}

// listExpired retries only the read, before any revocations or notifications.
func (s *Sweeper) listExpired(ctx context.Context, now time.Time) ([]*store.Request, error) {
	ctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	batch := s.batch()
	first, stopFirst := context.WithTimeout(ctx, 5*time.Second)
	expired, err := s.Store.ListExpired(first, now, batch)
	stopFirst()
	timedOut := errors.Is(err, context.DeadlineExceeded)
	if ctx.Err() != nil || (!timedOut && !store.IsDisconnect(err)) {
		return expired, err
	}
	expired, err = s.Store.ListExpired(ctx, now, batch)
	if !timedOut || !store.IsDisconnect(err) {
		return expired, err
	}
	// A stalled first read can be followed by a dead pooled connection.
	// Give the pool a moment before one last read within the same deadline.
	select {
	case <-ctx.Done():
		return nil, ctx.Err()
	case <-time.After(250 * time.Millisecond):
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	return s.Store.ListExpired(ctx, now, batch)
}

func (s *Sweeper) sweep(ctx context.Context) {
	now := time.Now().UTC()
	expired, err := s.listExpired(ctx, now)
	if err != nil {
		// Driver errors may include private data. Only log the category.
		reason := "query"
		switch {
		case errors.Is(err, context.Canceled):
			return
		case errors.Is(err, context.DeadlineExceeded):
			reason = "timeout"
		case store.IsDisconnect(err):
			reason = "connection"
		}
		s.Logger.Printf("approval expiry sweep failed reason=%s", reason)
		return
	}
	for _, req := range expired {
		if req.Status == store.StatusApproved && s.Revoker != nil {
			for _, f := range req.Files {
				if f.ShareID == "" {
					continue
				}
				if err := s.Revoker.RevokeShare(ctx, f.ShareID); err != nil {
					s.Logger.Printf("approval share revoke failed request=%s", req.ID)
				}
			}
		}
		hadLinks := req.Status == store.StatusApproved
		ok, err := s.Store.Transition(ctx, req.ID, req.Status, store.StatusExpired, "", "", now)
		if err != nil {
			s.Logger.Printf("approval expiry transition failed request=%s", req.ID)
			continue
		}
		if !ok {
			continue
		}
		req.Status = store.StatusExpired
		if s.Notifier != nil {
			if err := s.Notifier.NotifyExpired(ctx, req, hadLinks); err != nil {
				s.Logger.Printf("approval expiry notification failed request=%s", req.ID)
			}
		}
		if s.Cards != nil {
			decided := now
			req.DecidedAt = &decided
			req.ApproverEmail = ""
			cards, err := s.Store.ListApprovalCards(ctx, req.ID)
			if err != nil {
				s.Logger.Printf("approval cards lookup failed request=%s", req.ID)
				continue
			}
			if len(cards) > 0 {
				if err := s.Cards.UpdateApprovalCards(ctx, req, cards, string(store.StatusExpired), "", ""); err != nil {
					s.Logger.Printf("approval card update failed request=%s", req.ID)
				}
			}
		}
	}
}

// RevokeFile records the outcome independently of the HTTP timeout. A missing
// success event is itself sufficient for the next sweep to retry the DELETE.
func RevokeFile(ctx context.Context, st store.Store, revoker Revoker, f store.File, actor string) bool {
	if revoker == nil || ctx.Err() != nil {
		return false
	}
	event := &store.Event{RequestID: f.RequestID, FileID: f.ID, ActorEmail: actor, Action: "revoke_share", Outcome: "ok"}
	if err := revoker.RevokeShare(ctx, f.ShareID); err != nil {
		event.Outcome = "error"
		event.ErrorClass = "revoke_failed"
	}
	audit, cancel := context.WithTimeout(context.WithoutCancel(ctx), 3*time.Second)
	defer cancel()
	return st.AppendEvent(audit, event) == nil && event.Outcome == "ok"
}

type revocationQueue interface {
	PendingRevocations(context.Context, string, int) ([]store.File, error)
}

func (s *Sweeper) RetryRevocations(ctx context.Context) {
	queue, ok := s.Store.(revocationQueue)
	if !ok || s.Revoker == nil {
		return
	}
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	files, err := queue.PendingRevocations(ctx, "", s.batch())
	if err != nil {
		s.Logger.Print("approval revocation sweep query failed")
		return
	}
	for _, f := range files {
		if ctx.Err() != nil {
			return
		}
		if !RevokeFile(ctx, s.Store, s.Revoker, f, "") {
			s.Logger.Printf("approval share revoke pending request=%s", f.RequestID)
		}
	}
}
